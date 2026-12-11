"""Dependency-free local web dashboard for MythoFrame projects."""

from __future__ import annotations

import base64
import json
import hmac
import mimetypes
import re
import secrets
import socket
import threading
import time
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from mythoframe.asset_cleanup import (
    AssetCleanupBlocked,
    execute_rejected_asset_cleanup,
    plan_rejected_asset_cleanup,
)
from mythoframe.diagnostics import has_failures, run_doctor
from mythoframe.application import (
    accept_project_release_quality,
    accept_candidate_native_audio,
    approve_project_paid_batch,
    bulk_retry_project_jobs,
    cancel_project_paid_batch,
    create_demo_project,
    create_long_fixture_project,
    create_medium_fixture_project,
    create_next_stage_request,
    create_pilot_project,
    create_project,
    enqueue_fixture_images,
    enqueue_fixture_render,
    enqueue_fixture_videos,
    enqueue_media_operator_job,
    enqueue_openrouter_seedance_batch,
    enqueue_rough_cut_render,
    enqueue_simulated_external_batch,
    enqueue_stage_job,
    estimate_simulated_external_batch,
    event_payload,
    job_payload,
    list_project_summaries,
    media_operator_reference_snapshot,
    prepare_openrouter_seedance_batch,
    project_snapshot,
    reconcile_media_operator_job,
    request_payload,
    update_candidate_status,
)
from mythoframe.bundle import pack_project, unpack_project
from mythoframe.continuity import (
    set_character_reference_lock,
    set_shot_continuity_review,
    set_shot_negative_prompt,
    set_sibling_selection_policy,
    set_style_reference_lock,
    unlock_reference_lock,
)
from mythoframe.creative_attempts import (
    create_creative_attempt,
    update_creative_attempt_status,
)
from mythoframe.editing import build_project_edit_plan, export_project_sidecar, save_edit_pacing
from mythoframe.jobs import InvalidJobTransition, JobStore
from mythoframe.local_runtime import (
    ensure_comfy_running,
    ensure_ollama_running,
    local_runtime_status,
    stop_managed_services,
)
from mythoframe.local_studio import (
    create_local_production,
    enqueue_local_h3_shot_bundles,
    enqueue_local_h3_upscales,
    enqueue_local_preview,
)
from mythoframe.maintenance import (
    active_runtime_job_count,
    backup_runtime,
    cleanup_stale_temporary_files,
    plan_stale_temporary_cleanup,
    rebuild_runtime,
    restore_runtime,
    runtime_maintenance_status,
    workspace_mutation_guard,
)
from mythoframe.media import import_asset, load_asset_manifest
from mythoframe.planning import (
    PlanningValidationError,
    planning_payload,
    restore_history,
    save_characters,
    save_shots,
    save_sound_plan,
    save_story,
)
from mythoframe.provider_workbench import (
    collect_workbench_upload,
    confirm_workbench_destination,
    import_workbench_video,
    provider_workbench_payload,
)
from mythoframe.project import ProjectSpec, project_dir
from mythoframe.provider_profiles import DEFAULT_PROVIDER_PROFILE
from mythoframe.production import (
    load_production_profile,
    matching_destination_rights_confirmation,
    matching_exact_destination_rights_confirmation,
    record_destination_rights_confirmation,
    save_production_profile,
    shot_production_readiness,
)
from mythoframe.storage import RevisionConflict, assert_project_revision, project_lock, project_revision
from mythoframe.uploads import StorageFullError, cleanup_staging, stage_upload, validate_candidate_id
from mythoframe.review import (
    apply_output as apply_review_output,
    collect_request as collect_review_request,
    inspect_output as inspect_review_output,
    prompt_payload,
    repair_output as repair_review_output,
    restore_output_backup,
    review_payload,
    save_response,
)
from mythoframe.worker import LocalWorker
from mythoframe.worlds import link_world_reference, save_worlds


MAX_REQUEST_BYTES = 1_000_000
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
LOCAL_UI_MODES = ("manual_file", "codex_web")
DEFAULT_JOB_PAGE_SIZE = 100
MAX_JOB_PAGE_SIZE = 200


def _single_byte_range(value: str, file_size: int) -> tuple[int, int]:
    """Parse one RFC 7233 byte range, rejecting multipart or unsatisfiable input."""

    if file_size <= 0 or not value.startswith("bytes="):
        raise ValueError("Unsatisfiable byte range.")
    specification = value[6:].strip()
    if not specification or "," in specification or "-" not in specification:
        raise ValueError("Only one byte range is supported.")
    first, last = (part.strip() for part in specification.split("-", 1))
    try:
        if first:
            start = int(first)
            end = int(last) if last else file_size - 1
            if start < 0 or end < start or start >= file_size:
                raise ValueError("Unsatisfiable byte range.")
            return start, min(end, file_size - 1)
        suffix = int(last)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid byte range.") from exc
    if suffix <= 0:
        raise ValueError("Unsatisfiable byte range.")
    return max(0, file_size - suffix), file_size - 1


def _encode_job_cursor(created_utc: str, job_id: str) -> str:
    raw = json.dumps([created_utc, job_id], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_job_cursor(value: str) -> tuple[str, str]:
    try:
        padding = "=" * (-len(value) % 4)
        decoded = base64.urlsafe_b64decode((value + padding).encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid job cursor.") from exc
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or not all(isinstance(item, str) and item for item in payload)
    ):
        raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid job cursor.")
    return payload[0], payload[1]


class ApiError(Exception):
    """An expected HTTP API failure."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class MythoFrameServer(ThreadingHTTPServer):
    worker: LocalWorker
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self) -> None:
        # Windows SO_REUSEADDR can let two independent HTTP workers bind the
        # same endpoint. Requests may then reach stale code and either server
        # can stop the shared model runtime. Refuse the second listener.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def request_shutdown(self) -> None:
        """Stop ``serve_forever`` without blocking its request thread."""

        thread = threading.Thread(
            target=self.shutdown,
            name="mythoframe-http-shutdown",
            # Keep Python alive until shutdown has released serve_forever.  The
            # launcher can then run server_close and stop its SQLite worker
            # before the wrapper process exits.
            daemon=False,
        )
        thread.start()

    def server_close(self) -> None:
        if hasattr(self, "worker"):
            self.worker.stop()
        if hasattr(self, "workspace_root"):
            stop_managed_services(self.workspace_root)
        super().server_close()


def create_server(root: Path, host: str = "127.0.0.1", port: int = 8765) -> MythoFrameServer:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError(
            "The local dashboard currently binds to localhost only. "
            "Network exposure requires a separate security decision."
        )
    resolved_root = root.resolve()
    static_dir = Path(__file__).with_name("web") / "static"
    mutation_token = secrets.token_urlsafe(32)
    store = JobStore(resolved_root)

    class Handler(MythoFrameRequestHandler):
        workspace_root = resolved_root
        static_root = static_dir
        allowed_hosts = {"127.0.0.1", "localhost"}
        mutation_token = ""
        job_store = store
        worker: LocalWorker
        native_audio_playback_sessions: dict[str, dict[str, Any]] = {}
        native_audio_playback_lock = threading.Lock()

    server = MythoFrameServer((host, port), Handler)
    # A duplicate launch must fail before migration/upload cleanup or worker
    # startup can affect the already-running studio.
    try:
        store.migrate()
        cleanup_staging(resolved_root)
    except Exception:
        server.server_close()
        raise
    actual_port = int(server.server_address[1])
    Handler.mutation_token = mutation_token
    Handler.allowed_origins = {
        f"http://127.0.0.1:{actual_port}",
        f"http://localhost:{actual_port}",
    }
    server.mutation_token = mutation_token  # type: ignore[attr-defined]
    server.workspace_root = resolved_root  # type: ignore[attr-defined]
    worker = LocalWorker(resolved_root, store=store)
    Handler.worker = worker
    server.worker = worker
    worker.start()
    return server


def serve_local_app(root: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = create_server(root, host=host, port=port)
    actual_host, actual_port = server.server_address[:2]
    print(f"MythoFrame local dashboard: http://{actual_host}:{actual_port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping MythoFrame local dashboard.")
    finally:
        server.server_close()


class MythoFrameRequestHandler(BaseHTTPRequestHandler):
    workspace_root = Path.cwd()
    static_root = Path(__file__).with_name("web") / "static"
    allowed_hosts = {"127.0.0.1", "localhost"}
    allowed_origins: set[str] = set()
    mutation_token = ""
    job_store = JobStore(Path.cwd())
    worker: LocalWorker
    native_audio_playback_sessions: dict[str, dict[str, Any]] = {}
    native_audio_playback_lock = threading.Lock()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        try:
            self._validate_host()
            path = urlparse(self.path).path
            if path == "/api/health":
                self._json({"status": "ok", "service": "mythoframe-local"})
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self._send_security_headers()
                self.end_headers()
                return
            if path == "/api/session":
                self._validate_origin()
                self._json({"mutation_token": self.mutation_token})
                return
            if path == "/api/projects":
                self._json({"projects": list_project_summaries(self.workspace_root)})
                return
            if path == "/api/studio/status":
                from mythoframe.codex_director import codex_status
                self._json({"director": codex_status(refresh=True), "runtime": local_runtime_status(self.workspace_root)})
                return
            match = re.fullmatch(r"/api/studio/([^/]+)", path)
            if match:
                from mythoframe.studio import episode_snapshot
                self._json(episode_snapshot(self.workspace_root, unquote(match.group(1))))
                return
            match = re.fullmatch(r"/api/studio/([^/]+)/files/(.+)", path)
            if match:
                self._serve_project_media(unquote(match.group(1)), unquote(match.group(2)), studio_file=True)
                return
            if path == "/api/jobs":
                query = parse_qs(urlparse(self.path).query)
                project_slug = str(query.get("project", [""])[0]).strip() or None
                states = tuple(
                    value for raw in query.get("state", []) for value in raw.split(",") if value
                )
                try:
                    limit = int(query.get("limit", [str(DEFAULT_JOB_PAGE_SIZE)])[0])
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be an integer.") from exc
                if not 1 <= limit <= MAX_JOB_PAGE_SIZE:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        f"limit must be between 1 and {MAX_JOB_PAGE_SIZE}.",
                    )
                cursor = str(query.get("cursor", [""])[0]).strip()
                before = _decode_job_cursor(cursor) if cursor else None
                jobs = self.job_store.list_jobs(
                    project_slug=project_slug,
                    states=states or None,
                    limit=limit + 1,
                    before=before,
                )
                has_more = len(jobs) > limit
                page = jobs[:limit]
                total, state_counts = self.job_store.count_jobs_by_state(
                    project_slug=project_slug,
                    states=states or None,
                )
                self._json(
                    {
                        "jobs": [job_payload(job) for job in page],
                        "total": total,
                        "state_counts": state_counts,
                        "next_cursor": (
                            _encode_job_cursor(page[-1].created_utc, page[-1].id)
                            if has_more and page
                            else None
                        ),
                        "limit": limit,
                    }
                )
                return
            if path == "/api/providers":
                self._json({"providers": self.worker.providers.public_payload()})
                return
            if path == "/api/local-ai":
                status = local_runtime_status(self.workspace_root)
                status["active_runtime_job_count"] = active_runtime_job_count(self.workspace_root)
                self._json(status)
                return
            if path == "/api/doctor":
                query = parse_qs(urlparse(self.path).query)
                slug = str(query.get("project", [""])[0]).strip()
                project = project_dir(self.workspace_root, slug) if slug else None
                if project is not None and not project.exists():
                    raise FileNotFoundError(f"Project does not exist: {project}")
                checks = run_doctor(self.workspace_root, project)
                self._json(
                    {
                        "checks": [vars(check) for check in checks],
                        "has_failures": has_failures(checks),
                    }
                )
                return
            if path == "/api/maintenance":
                self._json(runtime_maintenance_status(self.workspace_root))
                return
            if path == "/api/maintenance/temp-cleanup":
                self._json(plan_stale_temporary_cleanup(self.workspace_root))
                return
            match = re.fullmatch(r"/api/jobs/([^/]+)", path)
            if match:
                job_id = unquote(match.group(1))
                self._json(
                    {
                        "job": job_payload(self.job_store.get_job(job_id)),
                        "attempts": [
                            vars(item) for item in self.job_store.list_attempts(job_id)
                        ],
                    }
                )
                return
            if path == "/api/events/stream":
                self._serve_event_stream()
                return
            if path == "/api/events":
                query = parse_qs(urlparse(self.path).query)
                try:
                    after = int(query.get("after", ["0"])[0])
                except ValueError as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "after must be an integer.") from exc
                job_id = str(query.get("job", [""])[0]).strip() or None
                project_slug = str(query.get("project", [""])[0]).strip() or None
                events = self.job_store.list_events(
                    job_id=job_id,
                    project_slug=project_slug,
                    after_id=after,
                )
                self._json(
                    {
                        "events": [event_payload(event) for event in events],
                        "cursor": events[-1].id if events else after,
                    }
                )
                return

            match = re.fullmatch(r"/api/bundles/([A-Za-z0-9._-]+\.mythoframe\.zip)", path)
            if match:
                self._serve_bundle_download(match.group(1))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)", path)
            if match:
                slug = unquote(match.group(1))
                self._json(project_snapshot(project_dir(self.workspace_root, slug)))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/provider-workbench", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                snapshot = project_snapshot(project)
                rights_cleared = bool(
                    snapshot.get("sequence_qa", {})
                    .get("release_readiness", {})
                    .get("rights_cleared")
                )
                provider_id = str(
                    parse_qs(urlparse(self.path).query).get("provider_id", [""])[0]
                ).strip()
                try:
                    payload = provider_workbench_payload(
                        project,
                        source_rights_cleared=rights_cleared,
                        provider_id=provider_id,
                    )
                except ValueError as exc:
                    payload = {
                        "available": False,
                        "manual_only": True,
                        "blocker": str(exc),
                    }
                else:
                    payload["available"] = True
                payload["revision"] = snapshot["revision"]
                self._json(payload)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(planning_payload(project))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/review", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(review_payload(self.workspace_root, project))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/asset-cleanup", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(plan_rejected_asset_cleanup(project))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/prompts/([^/]+)", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    prompt_payload(self.workspace_root, project, unquote(match.group(2)))
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/outputs/([^/]+)/([^/]+)/inspect", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    inspect_review_output(
                        project,
                        unquote(match.group(2)),
                        unquote(match.group(3)),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/media/(.+)", path)
            if match:
                self._serve_project_media(unquote(match.group(1)), unquote(match.group(2)))
                return

            self._serve_static(path)
        except Exception as exc:  # pragma: no cover - exercised through API behavior
            self._handle_exception(exc)

    def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        try:
            self._validate_host()
            path = urlparse(self.path).path
            match = re.fullmatch(r"/api/studio/([^/]+)/files/(.+)", path)
            if match:
                self._serve_project_media(unquote(match.group(1)), unquote(match.group(2)), head_only=True, studio_file=True)
                return
            match = re.fullmatch(r"/api/projects/([^/]+)/media/(.+)", path)
            if match:
                self._serve_project_media(
                    unquote(match.group(1)),
                    unquote(match.group(2)),
                    head_only=True,
                )
                return
            if path in {"", "/", "/index.html", "/app.js", "/styles.css", "/advanced", "/studio.html", "/studio.js", "/studio.css", "/image-tools.js", "/image-tools.css", "/voice-tools.js"}:
                self._serve_static(path, head_only=True)
                return
            raise ApiError(HTTPStatus.NOT_FOUND, "Page not found.")
        except Exception as exc:  # pragma: no cover - exercised through API behavior
            self._handle_exception(exc)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        try:
            # All dashboard writes cooperate with the same cross-process lock
            # used by ledger replacement. This closes the check/replace window
            # in which another request could otherwise enqueue a job that the
            # restore then silently discards.
            with workspace_mutation_guard(self.workspace_root):
                self._do_POST_guarded()
        except Exception as exc:  # pragma: no cover - exercised through API behavior
            self._handle_exception(exc)

    def _do_POST_guarded(self) -> None:
        try:
            self._validate_host()
            self._validate_origin()
            self._validate_mutation_token()
            path = urlparse(self.path).path
            if path == "/api/bundles/import":
                self._import_bundle_upload()
                return
            match = re.fullmatch(r"/api/projects/([^/]+)/uploads", path)
            if match:
                self._import_asset_upload(unquote(match.group(1)))
                return
            match = re.fullmatch(
                r"/api/projects/([^/]+)/provider-workbench/shots/(\d+)/upload",
                path,
            )
            if match:
                slug = unquote(match.group(1))
                shot_number = int(match.group(2))
                query = parse_qs(urlparse(self.path).query)
                try:
                    attempt = int(str(query.get("attempt", [""])[0]))
                    declared_length = int(self.headers.get("Content-Length", "0"))
                except ValueError as exc:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "attempt and Content-Length must be integers.",
                    ) from exc
                provider_id = str(query.get("provider_id", [""])[0]).strip()
                filename = unquote(str(query.get("filename", [""])[0]).strip())
                revision = self.headers.get("X-MythoFrame-Revision", "").strip()
                if not provider_id or not filename or not revision:
                    raise ApiError(
                        HTTPStatus.PRECONDITION_REQUIRED,
                        "provider_id, filename, and X-MythoFrame-Revision are required.",
                    )
                project = project_dir(self.workspace_root, slug)
                staged = stage_upload(
                    self.workspace_root,
                    asset_type="video_clip",
                    filename=filename,
                    content_type=self.headers.get("Content-Type", ""),
                    declared_length=declared_length,
                    stream=self.rfile,
                )
                try:
                    with project_lock(project):
                        assert_project_revision(project, revision)
                        result = collect_workbench_upload(
                            project,
                            staged.path,
                            shot_number=shot_number,
                            attempt=attempt,
                            provider_id=provider_id,
                            original_filename=staged.original_name,
                        )
                        response_revision = project_revision(project)
                    self._json(
                        {"result": result, "revision": response_revision},
                        status=HTTPStatus.CREATED,
                    )
                finally:
                    staged.path.unlink(missing_ok=True)
                return
            body = self._read_json(
                max_bytes=(36 * 1024 * 1024 if path in {"/api/local-productions", "/api/studio/episodes"}
                           else 29 * 1024 * 1024 if re.fullmatch(r"/api/studio/[^/]+/image-tool", path)
                           else 15 * 1024 * 1024 if re.fullmatch(r"/api/studio/[^/]+/manual-image", path) else MAX_REQUEST_BYTES)
            )

            if path == "/api/studio/episodes":
                from mythoframe.studio import create_episode
                self._json(create_episode(self.workspace_root, body), status=HTTPStatus.CREATED)
                self.worker.wake()
                return
            match = re.fullmatch(r"/api/studio/([^/]+)/(storyboards|generate|stop|revise|resume|retry-planning|manual-images|manual-image|image-tool|adopt-image-tool|voice-tool|audio-policy)", path)
            if match:
                from mythoframe.studio import enqueue_storyboards, generate_episode, assert_no_active_run, episode_snapshot, revise_episode, resume_episode
                slug, action = unquote(match.group(1)), match.group(2)
                project = project_dir(self.workspace_root, slug)
                with project_lock(project):
                    assert_project_revision(project, self._expected_revision(body))
                    if action == "audio-policy":
                        from mythoframe.speech_pipeline import configure
                        result = configure(self.workspace_root, project, body)
                    elif action == "voice-tool":
                        from mythoframe.voice_tools import enqueue
                        result = enqueue(self.workspace_root, slug, body)
                    elif action == "image-tool":
                        from mythoframe.image_tools import enqueue_image_tool
                        result = enqueue_image_tool(self.workspace_root, slug, body)
                    elif action == "adopt-image-tool":
                        from mythoframe.image_tools import adopt_image_tool
                        result = adopt_image_tool(self.workspace_root, slug, body)
                    elif action == "manual-images":
                        from mythoframe.manual_images import prepare_manual_images
                        result = prepare_manual_images(self.workspace_root, slug)
                    elif action == "manual-image":
                        from mythoframe.manual_images import upload_manual_image
                        result = upload_manual_image(self.workspace_root, slug, body)
                    elif action == "generate":
                        result = generate_episode(self.workspace_root, slug, body["expected_revision"], reviewed=body.get("reviewed") is True)
                    elif action == "resume":
                        snapshot = episode_snapshot(self.workspace_root, slug)
                        if any(self.worker.operation_active(job["id"]) for job in snapshot["jobs"]):
                            raise ApiError(HTTPStatus.CONFLICT, "The previous step is still stopping. Wait a moment before resuming.")
                        result = resume_episode(self.workspace_root, slug)
                    elif action == "retry-planning":
                        from mythoframe.studio import retry_planning_with
                        snapshot = episode_snapshot(self.workspace_root, slug)
                        if any(self.worker.operation_active(job["id"]) for job in snapshot["jobs"]):
                            raise ApiError(HTTPStatus.CONFLICT, "旧任务仍在退出，请稍候。")
                        result = retry_planning_with(self.workspace_root, slug, str(body.get("provider") or ""))
                    elif action == "revise":
                        result = revise_episode(self.workspace_root, slug, str(body.get("feedback") or ""))
                    elif action == "storyboards":
                        assert_no_active_run(self.workspace_root, slug)
                        job = enqueue_storyboards(self.workspace_root, slug, automatic=body.get("automatic") is True)
                        result = {"job_id": job.id}
                    else:
                        current = episode_snapshot(self.workspace_root, slug)
                        stopped = []
                        for job in current["jobs"]:
                            if job["state"] not in {"succeeded", "failed", "cancelled", "interrupted"}:
                                self.worker.cancel_job(job["id"])
                                stopped.append(job["id"])
                        result = {"stopped_job_ids": stopped}
                self.worker.wake()
                self._json(result)
                return

            if path == "/api/shutdown":
                self._json({"status": "stopping"}, status=HTTPStatus.ACCEPTED)
                self.wfile.flush()
                self.server.request_shutdown()  # type: ignore[attr-defined]
                return

            if path == "/api/local-ai/start":
                status = local_runtime_status(self.workspace_root)
                if not status["services"]["comfy"]["installed"]:
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "Local AI runtimes are not installed. See docs/local-studio.md.",
                    )
                if status.get("offline_planning_ready"):
                    ensure_ollama_running(self.workspace_root)
                ensure_comfy_running(self.workspace_root)
                status = local_runtime_status(self.workspace_root)
                status["active_runtime_job_count"] = active_runtime_job_count(self.workspace_root)
                self._json(status)
                return

            if path == "/api/local-ai/stop":
                if active_runtime_job_count(self.workspace_root):
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "Model engines cannot be stopped while tasks are active or awaiting action. "
                        "Cancel or finish those tasks, or stop the complete local studio so its worker stops too.",
                    )
                stop_managed_services(self.workspace_root)
                status = local_runtime_status(self.workspace_root)
                status["active_runtime_job_count"] = active_runtime_job_count(self.workspace_root)
                self._json(status)
                return

            if path == "/api/local-productions":
                if body.get("rights_confirmed") is not True:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "Confirm that you have the right to adapt the supplied material.",
                    )
                status = local_runtime_status(self.workspace_root)
                if not status.get("offline_planning_ready"):
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "The legacy offline planner is unavailable. Use the studio home page "
                        "and explicitly choose Codex Luna; no model will be downloaded automatically.",
                    )
                if not status["ready"] or not status["image_ready"]:
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "The local model stack is incomplete. See docs/local-studio.md, then refresh status.",
                    )
                result = create_local_production(
                    self.workspace_root,
                    title=str(body.get("title") or ""),
                    slug=str(body.get("slug") or ""),
                    source_text=str(body.get("source_text") or ""),
                    target_seconds=body.get("target_seconds", 20),
                    aspect_ratio=str(body.get("aspect_ratio") or "16:9"),
                    visual_style=str(
                        body.get("visual_style")
                        or "cinematic Chinese fantasy realism"
                    ),
                    language=str(body.get("language") or "zh-CN"),
                    rights_basis=str(body.get("rights_basis") or ""),
                    generation_profile=str(body.get("generation_profile") or "balanced"),
                    auto_queue_video=body.get("auto_queue_video") is not False,
                    source_images=(body.get("source_images") if isinstance(body.get("source_images"), list) else []),
                )
                self.worker.wake()
                self._json(
                    {
                        "project": project_snapshot(result["project_path"]),
                        "job": job_payload(result["job"]),
                        "local_ai": status,
                    },
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/local-h3/jobs", path)
            if match:
                slug = unquote(match.group(1))
                status = local_runtime_status(self.workspace_root)
                if not status["ready"] or not status["image_ready"]:
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "The local video or image model stack is incomplete. See docs/local-studio.md.",
                    )
                jobs = enqueue_local_h3_shot_bundles(self.workspace_root, slug)
                upscale_jobs = enqueue_local_h3_upscales(self.workspace_root, slug, jobs)
                preview_job = enqueue_local_preview(
                    self.workspace_root,
                    slug,
                    jobs,
                    delivery_jobs=upscale_jobs,
                )
                self.worker.wake()
                self._json(
                    {
                        "jobs": [job_payload(job) for job in jobs],
                        "upscale_jobs": [job_payload(job) for job in upscale_jobs],
                        "preview_job_id": preview_job.id,
                    },
                    status=HTTPStatus.CREATED,
                )
                return

            if path == "/api/maintenance/backup":
                self._json(
                    backup_runtime(
                        self.workspace_root,
                        reason=str(body.get("reason") or "manual-ui"),
                    ),
                    status=HTTPStatus.CREATED,
                )
                return
            if path == "/api/maintenance/restore":
                if body.get("confirmed") is not True:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "Runtime restore requires explicit confirmation.")
                relative = str(body.get("backup") or "").strip()
                if not relative:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a runtime backup to restore.")
                self._json(
                    self._with_worker_paused(
                        lambda: restore_runtime(self.workspace_root, Path(relative))
                    )
                )
                return
            if path == "/api/maintenance/rebuild":
                if body.get("confirmed") is not True or body.get("confirmation_phrase") != "REBUILD":
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "Runtime rebuild requires explicit confirmation and the phrase REBUILD.",
                    )
                self._json(self._with_worker_paused(lambda: rebuild_runtime(self.workspace_root)))
                return
            if path == "/api/maintenance/temp-cleanup":
                if body.get("confirmed") is not True:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "Temporary-file cleanup requires explicit confirmation.")
                self._json(
                    cleanup_stale_temporary_files(
                        self.workspace_root,
                        confirm=True,
                        confirmation_token=str(body.get("confirmation_token") or ""),
                    )
                )
                return

            if path == "/api/projects/pilot":
                slug = str(body.get("slug") or "pilot-scene")
                result = create_pilot_project(self.workspace_root, slug=slug)
                self._json(project_snapshot(result.path), status=HTTPStatus.CREATED)
                return

            if path == "/api/projects/medium-fixture":
                slug = str(body.get("slug") or "medium-beacon")
                result = create_medium_fixture_project(self.workspace_root, slug=slug)
                self._json(project_snapshot(result.path), status=HTTPStatus.CREATED)
                return

            if path == "/api/projects/long-fixture":
                slug = str(body.get("slug") or "long-beacon")
                result = create_long_fixture_project(
                    self.workspace_root,
                    slug=slug,
                    force=body.get("force") is True,
                )
                self._json(project_snapshot(result.path), status=HTTPStatus.CREATED)
                return

            if path == "/api/projects/demo":
                slug = str(body.get("slug") or "demo-lantern")
                result = create_demo_project(self.workspace_root, slug=slug)
                jobs = enqueue_fixture_images(self.workspace_root, result.path.name)
                self.worker.wake()
                snapshot = project_snapshot(result.path)
                snapshot["jobs"] = [job_payload(job) for job in jobs]
                self._json(snapshot, status=HTTPStatus.CREATED)
                return

            if path == "/api/projects":
                title = str(body.get("title") or "").strip()
                slug = str(body.get("slug") or title).strip()
                if not title or not slug:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "Both title and slug are required.")
                spec = ProjectSpec(
                    slug=slug,
                    title=title,
                    aspect_ratio=str(body.get("aspect_ratio") or "16:9"),
                    runtime=str(body.get("runtime") or "60-90 seconds"),
                    source_type=str(body.get("source_type") or "original"),
                )
                result = create_project(self.workspace_root, spec)
                self._json(
                    project_snapshot(result.path),
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/bundle", path)
            if match:
                result = pack_project(self.workspace_root, unquote(match.group(1)))
                self._json(
                    {
                        "bundle_id": result.path.name,
                        "files": result.files,
                        "jobs": result.jobs,
                        "events": result.events,
                        "attempts": result.attempts,
                        "download_url": f"/api/bundles/{result.path.name}",
                    },
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/provider-workbench/shots/(\d+)/(confirm-destination|import)",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                shot_number = int(match.group(2))
                action = match.group(3)
                provider_id = str(body.get("provider_id") or "").strip()
                if not provider_id:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "provider_id is required.")
                with project_lock(project):
                    assert_project_revision(project, self._expected_revision(body))
                    if action == "confirm-destination":
                        if body.get("rights_confirmed") is not True:
                            raise ApiError(
                                HTTPStatus.BAD_REQUEST,
                                "rights_confirmed must be true after reviewing the exact site and references.",
                            )
                        snapshot = project_snapshot(project)
                        rights_cleared = bool(
                            snapshot.get("sequence_qa", {})
                            .get("release_readiness", {})
                            .get("rights_cleared")
                        )
                        result = confirm_workbench_destination(
                            project,
                            shot_number=shot_number,
                            provider_id=provider_id,
                            source_rights_cleared=rights_cleared,
                        )
                    else:
                        try:
                            attempt = int(body.get("attempt"))
                        except (TypeError, ValueError) as exc:
                            raise ApiError(
                                HTTPStatus.BAD_REQUEST,
                                "attempt must be an integer.",
                            ) from exc
                        result = import_workbench_video(
                            project,
                            shot_number=shot_number,
                            attempt=attempt,
                            provider_id=provider_id,
                        )
                    revision = project_revision(project)
                self._json(
                    {"result": result, "revision": revision},
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/asset-cleanup", path)
            if match:
                candidate_ids = body.get("candidate_ids")
                if not isinstance(candidate_ids, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "candidate_ids must be an explicit JSON array.")
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    execute_rejected_asset_cleanup(
                        project,
                        candidate_ids,
                        expected_revision=self._expected_revision(body),
                        confirmed=body.get("confirmed") is True,
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/external/(estimate|jobs)", path)
            if match:
                slug, action = unquote(match.group(1)), match.group(2)
                shot_numbers = body.get("shot_numbers", [])
                if not isinstance(shot_numbers, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "shot_numbers must be a list.")
                arguments = {
                    "stage": str(body.get("stage") or "video"),
                    "shot_numbers": shot_numbers,
                    "candidate_count": int(body.get("candidate_count") or 1),
                }
                if action == "estimate":
                    self._json(estimate_simulated_external_batch(self.workspace_root, slug, **arguments))
                else:
                    simulation = body.get("simulation", {})
                    if not isinstance(simulation, dict):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "simulation must be an object.")
                    result = enqueue_simulated_external_batch(
                        self.workspace_root,
                        slug,
                        simulation=simulation,
                        **arguments,
                    )
                    self._json(
                        {
                            "jobs": [job_payload(job) for job in result["jobs"]],
                            "estimate": result["estimate"],
                            "approval_token": result["approval_token"],
                            "approvable_job_ids": result["approvable_job_ids"],
                            "approval_batch_id": result["approval_batch_id"],
                            "approval_scope": result["approval_scope"],
                            "approval_batch": result["approval_batch"],
                        },
                        status=HTTPStatus.CREATED,
                    )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/openrouter-seedance/(estimate|rights-confirmations|jobs)",
                path,
            )
            if match:
                slug, action = unquote(match.group(1)), match.group(2)
                allowed_fields = (
                    {"shot_numbers", "rights_confirmed", "expected_revision", "notes"}
                    if action == "rights-confirmations"
                    else {"shot_numbers"}
                )
                unknown = set(body) - allowed_fields
                if unknown:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "OpenRouter Seedance request accepts only shot_numbers; "
                        "prompts and media bindings are derived from canonical project files.",
                    )
                shot_numbers = body.get("shot_numbers")
                if shot_numbers is not None and not isinstance(shot_numbers, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "shot_numbers must be a list.")
                preflight = prepare_openrouter_seedance_batch(
                    self.workspace_root,
                    slug,
                    shot_numbers=shot_numbers,
                )
                rights_destination = {
                    "provider": "openrouter",
                    "model": "bytedance/seedance-2.0",
                    "site": "OpenRouter API",
                    "destination_url": "https://openrouter.ai/api/v1/videos",
                }
                project = project_dir(self.workspace_root, slug)
                profile = load_production_profile(project)
                rights_by_shot: list[dict[str, Any]] = []
                for shot in preflight["shots"]:
                    references = [
                        {
                            "candidate_ids": [str(shot.get("candidate_id") or "")],
                            "path": str(shot.get("first_frame_path") or ""),
                            "sha256": str(shot.get("first_frame_sha256") or ""),
                        },
                        *[
                            {
                                "candidate_ids": [str(reference.get("candidate_id") or "")],
                                "path": str(reference.get("path") or ""),
                                "sha256": str(reference.get("sha256") or ""),
                            }
                            for reference in preflight["references"]
                        ],
                    ]
                    confirmation = matching_exact_destination_rights_confirmation(
                        profile,
                        stage="video",
                        shot_number=int(shot["shot_number"]),
                        references=references,
                        **rights_destination,
                    )
                    rights_by_shot.append(
                        {
                            "shot_number": int(shot["shot_number"]),
                            "confirmed": confirmation is not None,
                            "confirmation_id": str(confirmation.get("confirmation_id") or "")
                            if confirmation
                            else "",
                            "references": references,
                        }
                    )
                public_preflight = {
                    "estimate": preflight["estimate"],
                    "shots": preflight["shots"],
                    "references": preflight["references"],
                    "submission_occurred": False,
                    "submission_ready": bool(preflight.get("submission_ready")),
                    "submission_blocker": str(preflight.get("submission_blocker") or ""),
                    "requires_explicit_paid_approval": True,
                    "rights_destination": rights_destination,
                    "rights_by_shot": rights_by_shot,
                    "rights_ready": all(item["confirmed"] for item in rights_by_shot),
                    "notice": (
                        "Local preflight only. No generation occurs until the exact paid "
                        "approval batch is created and then explicitly approved."
                    ),
                }
                if action == "estimate":
                    self._json(public_preflight)
                elif action == "rights-confirmations":
                    if body.get("rights_confirmed") is not True:
                        raise ApiError(
                            HTTPStatus.BAD_REQUEST,
                            "rights_confirmed must be true only after the user explicitly confirms "
                            "upload and generation rights for every displayed asset.",
                        )
                    with project_lock(project):
                        assert_project_revision(project, self._expected_revision(body))
                        confirmations: list[dict[str, Any]] = []
                        for item in rights_by_shot:
                            references = item["references"]
                            confirmations.append(
                                record_destination_rights_confirmation(
                                    project,
                                    stage="video",
                                    shot_number=int(item["shot_number"]),
                                    asset_ids=tuple(
                                        candidate_id
                                        for reference in references
                                        for candidate_id in reference["candidate_ids"]
                                        if candidate_id
                                    ),
                                    asset_paths=tuple(reference["path"] for reference in references),
                                    asset_hashes=tuple(reference["sha256"] for reference in references),
                                    notes=str(body.get("notes") or ""),
                                    **rights_destination,
                                )
                            )
                        revision = project_revision(project)
                    self._json(
                        {
                            "confirmations": confirmations,
                            "revision": revision,
                            "rights_destination": rights_destination,
                            "submission_occurred": False,
                            "notice": "Rights evidence recorded locally; no job or provider request was created.",
                        },
                        status=HTTPStatus.CREATED,
                    )
                else:
                    if not preflight.get("submission_ready"):
                        raise ApiError(
                            HTTPStatus.PRECONDITION_FAILED,
                            str(preflight.get("submission_blocker") or "Paid Seedance submission is not ready."),
                        )
                    missing_rights = [
                        str(item["shot_number"])
                        for item in rights_by_shot
                        if not item["confirmed"]
                    ]
                    if missing_rights:
                        raise ApiError(
                            HTTPStatus.FORBIDDEN,
                            "Paid Seedance batch creation requires a separate exact-destination "
                            "rights confirmation for every selected frame/reference. Missing or stale "
                            "Shot(s): " + ", ".join(missing_rights) + ".",
                        )
                    result = enqueue_openrouter_seedance_batch(
                        self.workspace_root,
                        slug,
                        shot_inputs=preflight["shot_inputs"],
                    )
                    self._json(
                        {
                            **public_preflight,
                            "jobs": [job_payload(job) for job in result["jobs"]],
                            "approval_token": result["approval_token"],
                            "approvable_job_ids": result["approvable_job_ids"],
                            "approval_batch_id": result["approval_batch_id"],
                            "approval_scope": result["approval_scope"],
                            "approval_batch": result["approval_batch"],
                        },
                        status=HTTPStatus.CREATED,
                    )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/operator-media", path)
            if match:
                slug = unquote(match.group(1))
                project = project_dir(self.workspace_root, slug)
                role = str(body.get("role") or "")
                target = body.get("target", {})
                if not isinstance(target, dict):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "target must be a JSON object.")
                audio_item = body.get("audio_item", {})
                if not isinstance(audio_item, dict):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "audio_item must be a JSON object.")
                try:
                    shot_number = int(body.get("shot_number"))
                except (TypeError, ValueError) as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "shot_number must be an integer.") from exc
                rights_confirmed = bool(body.get("destination_rights_confirmed"))
                rights_confirmation: dict[str, Any] = {}
                if not target and role in {"image", "video"}:
                    profile = load_production_profile(project)
                    choice = profile["stages"][role]
                    review = choice["review"]
                    cost = choice["cost"]
                    target = {
                        "provider": choice["provider"],
                        "site": choice["site"],
                        "model": choice["model"],
                        "url": choice["url"],
                        "candidate_count": choice["candidate_count"],
                        "settings": {
                            "aspect_ratio": choice["aspect_ratio"],
                            "resolution": choice["resolution"],
                            "duration_seconds": choice["duration_seconds"],
                            "audio_disposition": choice["audio_disposition"],
                        },
                        "operator_notes": choice["operator_notes"],
                        "paid": cost["paid"],
                        "estimated_cost_amount": cost["unit_amount"],
                        "currency": cost["currency"],
                        "cost_note": cost["estimate_notes"],
                        "terms_url": review["terms_url"],
                        "terms_reviewed": bool(review["terms_reviewed_utc"]),
                        "terms_reviewed_utc": review["terms_reviewed_utc"],
                        "pricing_url": review["pricing_url"],
                        "pricing_reviewed": bool(review["pricing_reviewed_utc"]),
                        "pricing_reviewed_utc": review["pricing_reviewed_utc"],
                        "expected_formats": [review["download_format"]] if review["download_format"] else [],
                    }
                    references = media_operator_reference_snapshot(
                        project,
                        shot_number,
                        role=role,
                        require_video_source=(role == "video"),
                    )["references"]
                    readiness = shot_production_readiness(
                        profile,
                        load_asset_manifest(project),
                        shot_number,
                        required_references={role: references},
                    )
                    rights_confirmed = not any(
                        "rights" in str(item.get("code") or "")
                        for item in readiness[role]["blockers"]
                    )
                    matched = matching_destination_rights_confirmation(
                        profile,
                        role,
                        shot_number,
                        references,
                    )
                    rights_confirmation = matched or {}
                elif not target and role == "audio":
                    target = {
                        "provider": "manual_file",
                        "site": "local file import",
                        "model": "local-audio-operator",
                        "candidate_count": 1,
                        "operator_notes": (
                            "Create or obtain this exact audio item locally, then import the "
                            "original file with the linked task ID."
                        ),
                        "paid": False,
                        "terms_reviewed": True,
                        "pricing_reviewed": True,
                        "expected_formats": ["wav", "mp3", "m4a"],
                    }
                    rights_confirmed = True
                job = enqueue_media_operator_job(
                    self.workspace_root,
                    slug,
                    role=role,
                    shot_number=shot_number,
                    mode=str(body.get("mode") or "manual_file"),
                    target=target,
                    audio_item=audio_item,
                    destination_rights_confirmed=rights_confirmed,
                    rights_confirmation=rights_confirmation,
                    expected_revision=self._expected_revision(body),
                )
                self.worker.wake()
                self._json(job_payload(job), status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/production-profile", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                profile = body.get("profile")
                if not isinstance(profile, dict):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "profile must be a JSON object.")
                with project_lock(project):
                    assert_project_revision(project, self._expected_revision(body))
                    save_production_profile(project, profile)
                    revision = project_revision(project)
                self._json({"profile": load_production_profile(project), "revision": revision})
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/rights-confirmations", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                stage = str(body.get("stage") or "")
                if stage not in {"image", "video"}:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "stage must be image or video.")
                try:
                    shot_number = int(body.get("shot_number"))
                except (TypeError, ValueError) as exc:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "shot_number must be an integer.") from exc
                with project_lock(project):
                    assert_project_revision(project, self._expected_revision(body))
                    profile = load_production_profile(project)
                    choice = profile.get("stages", {}).get(stage, {})
                    if not isinstance(choice, dict):
                        raise ValueError("Configure the production stage before confirming rights.")
                    reference_snapshot = media_operator_reference_snapshot(
                        project,
                        shot_number,
                        role=stage,
                        require_video_source=False,
                    )
                    references = reference_snapshot["references"]
                    asset_ids = [
                        candidate_id
                        for reference in references
                        for candidate_id in reference.get("candidate_ids", [])
                    ]
                    asset_paths = [
                        str(reference.get("path") or "")
                        for reference in references
                        if str(reference.get("path") or "")
                    ]
                    asset_hashes = [
                        str(reference.get("sha256") or "")
                        for reference in references
                        if str(reference.get("sha256") or "")
                    ]
                    confirmation = record_destination_rights_confirmation(
                        project,
                        stage=stage,
                        shot_number=shot_number,
                        provider=str(choice.get("provider") or ""),
                        site=str(choice.get("site") or ""),
                        destination_url=str(choice.get("url") or ""),
                        asset_ids=tuple(dict.fromkeys(asset_ids)),
                        asset_paths=tuple(dict.fromkeys(asset_paths)),
                        asset_hashes=tuple(dict.fromkeys(asset_hashes)),
                        notes=str(body.get("notes") or ""),
                    )
                    revision = project_revision(project)
                self._json({"confirmation": confirmation, "revision": revision}, status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/next", path)
            if match:
                slug = unquote(match.group(1))
                mode = str(body.get("mode") or "manual_file")
                if mode not in LOCAL_UI_MODES:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "The dashboard currently supports manual_file or codex_web requests.",
                    )
                expected_revision = str(body.get("expected_revision") or "").strip()
                if not expected_revision:
                    raise ApiError(
                        HTTPStatus.PRECONDITION_REQUIRED,
                        "expected_revision is required. Refresh the project and retry.",
                    )
                request = create_next_stage_request(
                    self.workspace_root,
                    slug,
                    mode=mode,
                    provider_profile=str(
                        body.get("provider_profile") or DEFAULT_PROVIDER_PROFILE
                    ),
                    target_site=str(body.get("target_site") or ""),
                    target_model=str(body.get("target_model") or ""),
                    operator_notes=str(body.get("operator_notes") or ""),
                    expected_revision=expected_revision,
                )
                if request is None:
                    self._json({"complete": True, "request": None})
                else:
                    self._json(
                        {"complete": False, "request": request_payload(request, False)},
                        status=HTTPStatus.CREATED,
                    )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/stage-jobs", path)
            if match:
                slug = unquote(match.group(1))
                stage = str(body.get("stage") or "").strip()
                mode = str(body.get("mode") or "manual_file")
                if not stage:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "stage is required.")
                job = enqueue_stage_job(
                    self.workspace_root,
                    slug,
                    stage,
                    mode=mode,
                    input={
                        "provider_profile": str(body.get("provider_profile") or DEFAULT_PROVIDER_PROFILE),
                        "target_site": str(body.get("target_site") or ""),
                        "target_model": str(body.get("target_model") or ""),
                        "operator_notes": str(body.get("operator_notes") or ""),
                    },
                )
                self.worker.wake()
                self._json(job_payload(job), status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/story", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                result = save_story(
                    project,
                    body,
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._planning_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/characters", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                result = save_characters(
                    project,
                    body.get("characters", []),
                    consistency_rules=body.get("consistency_rules", []),
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._planning_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/shots", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                result = save_shots(
                    project,
                    body.get("shots", []),
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._planning_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/sound", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                result = save_sound_plan(
                    project,
                    body.get("voice_lines", []),
                    body.get("sound_cues", []),
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._planning_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/worlds", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                model = save_worlds(
                    project,
                    {
                        "version": 1,
                        "locations": body.get("locations", []),
                        "scenes": body.get("scenes", []),
                        "props": body.get("props", []),
                        "continuity_rules": body.get("continuity_rules", []),
                        "updated_utc": str(body.get("updated_utc") or ""),
                    },
                    expected_revision=self._expected_revision(body),
                )
                self._json(
                    {
                        "worlds": model,
                        "revision": project_revision(project),
                        "project": project_snapshot(project),
                    }
                )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/shots/(\d+)/creative-attempts",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                try:
                    prompt_revision = int(body.get("prompt_revision"))
                except (TypeError, ValueError) as exc:
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "prompt_revision must be an integer.",
                    ) from exc
                desired_output = body.get("desired_output", {})
                operator_target = body.get("operator_target", {})
                settings = body.get("settings", {})
                for field, value in (
                    ("desired_output", desired_output),
                    ("operator_target", operator_target),
                    ("settings", settings),
                ):
                    if not isinstance(value, dict):
                        raise ApiError(
                            HTTPStatus.BAD_REQUEST,
                            f"{field} must be a JSON object.",
                        )
                result = create_creative_attempt(
                    project,
                    shot_number=int(match.group(2)),
                    output_role=str(body.get("output_role") or ""),
                    prompt=str(body.get("prompt") or ""),
                    prompt_revision=prompt_revision,
                    reason=str(body.get("reason") or ""),
                    drift_labels=self._string_list(body, "drift_labels"),
                    source_candidate_id=str(body.get("source_candidate_id") or ""),
                    parent_attempt_id=str(body.get("parent_attempt_id") or ""),
                    reference_assets=self._string_list(body, "reference_assets"),
                    character_ids=self._string_list(body, "character_ids"),
                    desired_output=desired_output,
                    operator_target=operator_target,
                    settings=settings,
                    notes=str(body.get("notes") or ""),
                    expected_revision=self._expected_revision(body),
                )
                self._json(
                    self._creative_attempt_result(project, result),
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/creative-attempts/([^/]+)/status",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                to_status = str(body.get("to_status") or body.get("status") or "")
                result = update_creative_attempt_status(
                    project,
                    unquote(match.group(2)),
                    to_status,
                    note=str(body.get("note") or ""),
                    result_candidate_ids=self._string_list(
                        body, "result_candidate_ids"
                    ),
                    selected_candidate_id=str(
                        body.get("selected_candidate_id") or ""
                    ),
                    external_request_id=str(body.get("external_request_id") or ""),
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._creative_attempt_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/planning/history/([^/]+)/restore", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                result = restore_history(
                    project,
                    unquote(match.group(2)),
                    expected_revision=self._expected_revision(body),
                )
                self._json(self._planning_result(project, result))
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/requests/([^/]+)/response", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    save_response(
                        project,
                        unquote(match.group(2)),
                        str(body.get("response") or ""),
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/requests/([^/]+)/collect", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    collect_review_request(
                        project,
                        unquote(match.group(2)),
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/outputs/([^/]+)/([^/]+)/(repair|apply)", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                stage, output_id, action = (
                    unquote(match.group(2)),
                    unquote(match.group(3)),
                    match.group(4),
                )
                expected_revision = self._expected_revision(body)
                if action == "repair":
                    result = repair_review_output(
                        project,
                        stage,
                        output_id,
                        expected_revision=expected_revision,
                    )
                else:
                    result = apply_review_output(
                        project,
                        stage,
                        output_id,
                        expected_revision=expected_revision,
                    )
                self._json(result)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/applied-backups/([^/]+)/restore", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    restore_output_backup(
                        project,
                        unquote(match.group(2)),
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/fixture/videos", path)
            if match:
                jobs = enqueue_fixture_videos(self.workspace_root, unquote(match.group(1)))
                self.worker.wake()
                self._json({"jobs": [job_payload(job) for job in jobs]}, status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/fixture/render", path)
            if match:
                job = enqueue_fixture_render(self.workspace_root, unquote(match.group(1)))
                self.worker.wake()
                self._json(job_payload(job), status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/edit-plan/draft", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    build_project_edit_plan(
                        project,
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/edit-plan/timing", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                controls = body.get("controls")
                if not isinstance(controls, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "controls must be a JSON array.")
                self._json(
                    save_edit_pacing(
                        project,
                        controls,
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/release-review/accept", path)
            if match:
                checks = body.get("checks")
                if not isinstance(checks, dict):
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "checks must be a JSON object.",
                    )
                self._json(
                    accept_project_release_quality(
                        self.workspace_root,
                        unquote(match.group(1)),
                        accepted=body.get("accepted") is True,
                        checks=checks,
                        reviewer=str(body.get("reviewer") or ""),
                        notes=str(body.get("notes") or ""),
                        expected_revision=self._expected_revision(body),
                    )
                )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/exports/(manifest|srt|vtt|shot-csv|edl|asset-list)",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    export_project_sidecar(
                        project,
                        match.group(2),
                        expected_revision=self._expected_revision(body),
                    ),
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/render", path)
            if match:
                job = enqueue_rough_cut_render(
                    self.workspace_root,
                    unquote(match.group(1)),
                    expected_revision=self._expected_revision(body),
                )
                self.worker.wake()
                self._json(job_payload(job), status=HTTPStatus.CREATED)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/continuity/policy", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                self._json(
                    {
                        "continuity_review": set_sibling_selection_policy(
                            project,
                            str(body.get("policy") or ""),
                            expected_revision=self._expected_revision(body),
                        ),
                        "revision": project_revision(project),
                    }
                )
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/continuity/style-lock", path)
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                expected_revision = self._expected_revision(body)
                if str(body.get("action") or "save") == "unlock":
                    model = unlock_reference_lock(
                        project,
                        "style",
                        expected_revision=expected_revision,
                    )
                else:
                    model = set_style_reference_lock(
                        project,
                        reference_candidate_ids=self._string_list(body, "reference_candidate_ids"),
                        reference_assets=self._string_list(body, "reference_assets"),
                        positive_prompt=str(body.get("positive_prompt") or ""),
                        negative_prompt=str(body.get("negative_prompt") or ""),
                        notes=str(body.get("notes") or ""),
                        locked=bool(body.get("locked", True)),
                        expected_revision=expected_revision,
                    )
                self._json({"continuity_review": model, "revision": project_revision(project)})
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/continuity/characters/([^/]+)/(lock|unlock)",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                character_id = unquote(match.group(2))
                expected_revision = self._expected_revision(body)
                if match.group(3) == "unlock":
                    model = unlock_reference_lock(
                        project,
                        "character",
                        character_id=character_id,
                        expected_revision=expected_revision,
                    )
                else:
                    model = set_character_reference_lock(
                        project,
                        character_id,
                        reference_candidate_ids=self._string_list(body, "reference_candidate_ids"),
                        reference_assets=self._string_list(body, "reference_assets"),
                        identity_prompt=str(body.get("identity_prompt") or ""),
                        negative_prompt=str(body.get("negative_prompt") or ""),
                        notes=str(body.get("notes") or ""),
                        locked=bool(body.get("locked", True)),
                        expected_revision=expected_revision,
                    )
                self._json({"continuity_review": model, "revision": project_revision(project)})
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/continuity/shots/(\d+)/(review|negative-prompt)",
                path,
            )
            if match:
                project = project_dir(self.workspace_root, unquote(match.group(1)))
                shot_number = int(match.group(2))
                expected_revision = self._expected_revision(body)
                if match.group(3) == "negative-prompt":
                    result = set_shot_negative_prompt(
                        project,
                        shot_number,
                        str(body.get("negative_prompt") or ""),
                        expected_revision=expected_revision,
                    )
                else:
                    model = set_shot_continuity_review(
                        project,
                        shot_number,
                        character_ids=self._string_list(body, "character_ids"),
                        drift_labels=self._string_list(body, "drift_labels"),
                        retry_reason=str(body.get("retry_reason") or ""),
                        notes=str(body.get("notes") or ""),
                        expected_revision=expected_revision,
                    )
                    result = {
                        "continuity_review": model,
                        "revision": project_revision(project),
                    }
                self._json(result)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/candidates/([^/]+)", path)
            if match:
                expected_revision = str(body.get("expected_revision") or "").strip()
                if not expected_revision:
                    raise ApiError(
                        HTTPStatus.PRECONDITION_REQUIRED,
                        "expected_revision is required. Refresh the project and retry.",
                    )
                result = update_candidate_status(
                    self.workspace_root,
                    unquote(match.group(1)),
                    unquote(match.group(2)),
                    status=str(body.get("status") or "selected"),
                    expected_revision=expected_revision,
                    drift_labels=self._string_list(body, "drift_labels"),
                    retry_reason=str(body.get("retry_reason") or ""),
                    notes=str(body.get("notes") or ""),
                    reviewed=bool(body.get("reviewed")),
                    motion_reviewed=bool(body.get("motion_reviewed")),
                    motion_issues=self._string_list(body, "motion_issues"),
                    motion_notes=str(body.get("motion_notes") or ""),
                )
                self._json(result)
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/candidates/([^/]+)/native-audio-playback-session",
                path,
            )
            if match:
                self._json(
                    self._start_native_audio_playback_session(
                        unquote(match.group(1)),
                        unquote(match.group(2)),
                        body,
                    ),
                    status=HTTPStatus.CREATED,
                )
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/candidates/([^/]+)/native-audio-acceptance",
                path,
            )
            if match:
                line_ids = body.get("line_ids")
                if not isinstance(line_ids, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "line_ids must be a list.")
                cue_ids = body.get("cue_ids")
                if not isinstance(cue_ids, list):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "cue_ids must be a list.")
                slug = unquote(match.group(1))
                candidate_id = unquote(match.group(2))
                expected_revision = self._expected_revision(body)
                playback_proof = self._validate_native_audio_playback_session(
                    slug,
                    candidate_id,
                    expected_revision,
                    body.get("playback_proof"),
                )
                result = accept_candidate_native_audio(
                    self.workspace_root,
                    slug,
                    candidate_id,
                    line_ids=line_ids,
                    cue_ids=cue_ids,
                    watched_entire_clip=body.get("watched_entire_clip") is True,
                    accepted=body.get("accepted") is True,
                    expected_revision=expected_revision,
                    playback_proof=playback_proof,
                    notes=str(body.get("notes") or ""),
                )
                self._consume_native_audio_playback_session(str(playback_proof["session_id"]))
                self._json(result)
                return

            match = re.fullmatch(r"/api/projects/([^/]+)/jobs/bulk-retry", path)
            if match:
                job_ids = body.get("job_ids")
                if not isinstance(job_ids, list):
                    raise ApiError(
                        HTTPStatus.BAD_REQUEST,
                        "job_ids must be a list of explicit job IDs.",
                    )
                result = bulk_retry_project_jobs(
                    self.workspace_root,
                    unquote(match.group(1)),
                    job_ids,
                )
                if result["retried_count"]:
                    self.worker.wake()
                self._json(result)
                return

            match = re.fullmatch(
                r"/api/projects/([^/]+)/approval-batches/([^/]+)/(approve|cancel)",
                path,
            )
            if match:
                slug = unquote(match.group(1))
                batch_id = unquote(match.group(2))
                action = match.group(3)
                if action == "cancel":
                    result = cancel_project_paid_batch(
                        self.workspace_root,
                        slug,
                        batch_id,
                    )
                else:
                    scope = body.get("scope")
                    if not isinstance(scope, dict):
                        raise ApiError(
                            HTTPStatus.BAD_REQUEST,
                            "scope must be the exact approval_scope object returned when the batch was created.",
                        )
                    result = approve_project_paid_batch(
                        self.workspace_root,
                        slug,
                        batch_id,
                        approval_token=str(body.get("approval_token") or ""),
                        scope=scope,
                    )
                    self.worker.wake()
                self._json(result)
                return

            match = re.fullmatch(r"/api/jobs/([^/]+)/(approve|retry|cancel)", path)
            if match:
                job_id, action = unquote(match.group(1)), match.group(2)
                if action == "approve":
                    job = self.job_store.approve_job(
                        job_id,
                        str(body.get("approval_token") or ""),
                    )
                elif action == "retry":
                    if self.worker.operation_active(job_id):
                        raise ApiError(HTTPStatus.CONFLICT, "The previous step is still stopping. Wait a moment before retrying.")
                    job = self.job_store.retry_job(job_id)
                else:
                    job = self.worker.cancel_job(job_id)
                self.worker.wake()
                self._json(job_payload(job))
                return

            raise ApiError(HTTPStatus.NOT_FOUND, "API route not found.")
        except Exception as exc:  # pragma: no cover - exercised through API behavior
            self._handle_exception(exc)

    def log_message(self, format: str, *args: object) -> None:
        print(f"[mythoframe-ui] {self.address_string()} {format % args}")

    def _read_json(self, *, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header.") from exc
        if length < 0 or length > max_bytes:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large.")
        if length == 0:
            return {}
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON.") from exc
        if not isinstance(value, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Request body must be a JSON object.")
        return value

    def _expected_revision(self, body: dict[str, Any]) -> str:
        revision = str(body.get("expected_revision") or "").strip()
        if not revision:
            raise ApiError(
                HTTPStatus.PRECONDITION_REQUIRED,
                "expected_revision is required. Refresh the project and retry.",
            )
        return revision

    def _with_worker_paused(self, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        self.worker.stop(timeout=5.0)
        try:
            worker_thread = getattr(self.worker, "_thread", None)
            if worker_thread is not None and worker_thread.is_alive():
                raise ApiError(
                    HTTPStatus.CONFLICT,
                    "Runtime restore/rebuild could not safely pause the local worker. "
                    "Wait for the current adapter operation to finish and retry.",
                )
            if active_runtime_job_count(self.workspace_root):
                raise ApiError(
                    HTTPStatus.CONFLICT,
                    "Runtime restore/rebuild is blocked while tasks are active or awaiting action. "
                    "Finish or cancel them first.",
                )
            return operation()
        finally:
            self.worker.start()

    def _string_list(self, body: dict[str, Any], field: str) -> list[str]:
        value = body.get(field, [])
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{field} must be a string list.")
        return [item for item in value if item.strip()]

    def _planning_result(self, project: Path, result: Any) -> dict[str, Any]:
        return {
            "written_files": [path.relative_to(project).as_posix() for path in result.written_files],
            "backup_id": result.backup_dir.name,
            "revision": result.revision,
        }

    def _creative_attempt_result(
        self,
        project: Path,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "attempt": result["attempt"],
            "revision": result["revision"],
            "handoff_json": result["handoff_json"].relative_to(project).as_posix(),
            "handoff_markdown": result["handoff_markdown"]
            .relative_to(project)
            .as_posix(),
        }

    def _validate_host(self) -> None:
        raw_host = self.headers.get("Host", "")
        hostname = urlsplit(f"//{raw_host}").hostname
        if hostname is None or hostname.lower() not in self.allowed_hosts:
            raise ApiError(HTTPStatus.FORBIDDEN, "Untrusted Host header.")

    def _validate_origin(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin.rstrip("/") not in self.allowed_origins:
            raise ApiError(HTTPStatus.FORBIDDEN, "Untrusted request origin.")

    def _validate_mutation_token(self) -> None:
        supplied = self.headers.get("X-MythoFrame-Token", "")
        if not supplied or not hmac.compare_digest(supplied, self.mutation_token):
            raise ApiError(HTTPStatus.FORBIDDEN, "Missing or invalid mutation token.")

    def _json(self, payload: object, status: int = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_static(self, path: str, *, head_only: bool = False) -> None:
        relative = "studio.html" if path in ("", "/") else "index.html" if path in {"/advanced", "/advanced/"} else path.removeprefix("/")
        if relative not in {"index.html", "app.js", "styles.css", "studio.html", "studio.js", "studio.css", "image-tools.js", "image-tools.css", "voice-tools.js"}:
            raise ApiError(HTTPStatus.NOT_FOUND, "Page not found.")
        target = self.static_root / relative
        if not target.exists():
            raise ApiError(HTTPStatus.NOT_FOUND, f"Missing dashboard asset: {relative}")
        data = target.read_bytes()
        # Windows MIME registry contents vary by machine; these three assets
        # are a closed allowlist and must keep stable nosniff-compatible types.
        content_type = {
            "index.html": "text/html",
            "app.js": "text/javascript",
            "styles.css": "text/css",
            "studio.html": "text/html",
            "studio.js": "text/javascript",
            "voice-tools.js": "text/javascript",
            "image-tools.js": "text/javascript",
            "image-tools.css": "text/css",
            "studio.css": "text/css",
        }[relative]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _serve_project_media(
        self,
        slug: str,
        relative: str,
        *,
        head_only: bool = False,
        studio_file: bool = False,
    ) -> None:
        project = project_dir(self.workspace_root, slug).resolve()
        if not project.exists():
            raise FileNotFoundError(f"Project does not exist: {project}")
        normalized = relative.replace("\\", "/").lstrip("/")
        # Prepared frames can originate from a reviewed local upload or built-in
        # image generation, not only inputs/studio-frames. Expose exactly the
        # registered image roles, never the whole private inputs directory.
        reviewed_inputs: set[str] = set()
        if studio_file and normalized.startswith("inputs/"):
            from mythoframe.studio import read_json
            prepared = read_json(project / "production/frames.json").get("prepared_frames", {})
            if isinstance(prepared, dict):
                for roles in prepared.values():
                    if isinstance(roles, dict):
                        for role in roles.values():
                            if isinstance(role, dict) and isinstance(role.get("path"), str):
                                reviewed_inputs.add(role["path"].replace("\\", "/"))
        studio_allowed = studio_file and (
            normalized in {"script.md", "adaptation.md", "shot_table.csv", "characters.json", "worlds.json", "voice_lines.csv", "sound_plan.csv", "video_prompts.csv"}
            or (normalized.startswith("inputs/studio-frames/") and Path(normalized).suffix.lower() == ".png")
            or (normalized in reviewed_inputs and Path(normalized).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"})
        )
        if not normalized.startswith("assets/") and not studio_allowed:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Only project assets may be served.")
        target = (project / normalized).resolve()
        try:
            target.relative_to(project)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Media path escapes the project.") from exc
        if not target.is_file():
            raise FileNotFoundError(f"Media does not exist: {normalized}")
        file_size = target.stat().st_size
        range_header = str(self.headers.get("Range") or "").strip()
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK
        if range_header:
            try:
                start, end = _single_byte_range(range_header, file_size)
            except ValueError:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-cache")
                self._send_security_headers()
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        content_length = max(0, end - start + 1)
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        if head_only or content_length == 0:
            return
        with target.open("rb") as source:
            source.seek(start)
            remaining = content_length
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _serve_event_stream(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        try:
            after = int(query.get("after", [self.headers.get("Last-Event-ID", "0")])[0])
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "after must be an integer.") from exc
        project_slug = str(query.get("project", [""])[0]).strip() or None
        deadline = time.monotonic() + 5.0
        events = self.job_store.list_events(
            project_slug=project_slug,
            after_id=max(0, after),
        )
        while not events and time.monotonic() < deadline:
            time.sleep(0.2)
            events = self.job_store.list_events(
                project_slug=project_slug,
                after_id=max(0, after),
            )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self._send_security_headers()
        self.end_headers()
        try:
            self.wfile.write(b"retry: 1200\n")
            for event in events:
                payload = json.dumps(event_payload(event), ensure_ascii=False, separators=(",", ":"))
                self.wfile.write(f"id: {event.id}\nevent: job_event\ndata: {payload}\n\n".encode("utf-8"))
            if not events:
                self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _serve_bundle_download(self, bundle_id: str) -> None:
        bundles = (self.workspace_root / "bundles").resolve()
        target = (bundles / bundle_id).resolve()
        try:
            target.relative_to(bundles)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Bundle path escapes the workspace.") from exc
        if not target.is_file():
            raise FileNotFoundError(f"Bundle does not exist: {bundle_id}")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(target.stat().st_size))
        self.send_header("Content-Disposition", f'attachment; filename="{bundle_id}"')
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.end_headers()
        with target.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                self.wfile.write(chunk)

    def _import_bundle_upload(self) -> None:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header.") from exc
        if length < 4 or length > MAX_BUNDLE_BYTES:
            raise ApiError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Bundle must be between 4 bytes and {MAX_BUNDLE_BYTES // (1024 * 1024)} MB.",
            )
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        allowed_types = {
            "application/zip",
            "application/x-zip-compressed",
            "application/octet-stream",
            "application/vnd.mythoframe.bundle",
        }
        if content_type not in allowed_types:
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Upload must be a MythoFrame ZIP bundle.")
        staging = self.workspace_root / ".mythoframe" / "staging" / "bundle-imports"
        staging.mkdir(parents=True, exist_ok=True)
        upload = staging / f"{secrets.token_hex(16)}.mythoframe.zip"
        remaining = length
        try:
            with upload.open("wb") as destination:
                while remaining:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ApiError(HTTPStatus.BAD_REQUEST, "Bundle upload ended unexpectedly.")
                    destination.write(chunk)
                    remaining -= len(chunk)
            with upload.open("rb") as source:
                if source.read(4)[:2] != b"PK":
                    raise ApiError(HTTPStatus.BAD_REQUEST, "Uploaded file is not a ZIP bundle.")
            query = parse_qs(urlparse(self.path).query)
            requested_slug = str(query.get("slug", [""])[0]).strip() or None
            result = unpack_project(self.workspace_root, upload, slug=requested_slug)
            self._json(
                {
                    "project": project_snapshot(result.path),
                    "files": result.files,
                    "archived_history": {
                        "jobs": result.jobs,
                        "events": result.events,
                        "attempts": result.attempts,
                    },
                },
                status=HTTPStatus.CREATED,
            )
        finally:
            upload.unlink(missing_ok=True)

    def _import_asset_upload(self, slug: str) -> None:
        query = parse_qs(urlparse(self.path).query)
        asset_type = str(query.get("asset_type", [""])[0]).strip()
        filename = unquote(str(query.get("filename", [""])[0]).strip())
        candidate_id = validate_candidate_id(str(query.get("candidate_id", [""])[0]))
        revision = self.headers.get("X-MythoFrame-Revision", "").strip()
        if not revision:
            raise ApiError(
                HTTPStatus.PRECONDITION_REQUIRED,
                "X-MythoFrame-Revision is required. Refresh the project and retry.",
            )
        try:
            declared_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header.") from exc

        def optional_integer(name: str) -> int | None:
            value = str(query.get(name, [""])[0]).strip()
            if not value:
                return None
            try:
                return int(value)
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be an integer.") from exc

        shot_number = optional_integer("shot")
        line_number = optional_integer("line")
        cue_id = str(query.get("cue", [""])[0]).strip()
        entity = str(query.get("entity", [""])[0]).strip() or None
        job_id = str(query.get("job_id", [""])[0]).strip()
        linked_job = None
        linked_attempt = None
        if job_id:
            linked_job = self.job_store.get_job(job_id)
            if linked_job.archived:
                raise ValueError("Archived bundle history cannot receive new media.")
            if linked_job.project_slug != slug:
                raise ValueError("The linked task belongs to a different project.")
            if linked_job.shot_number is not None:
                if shot_number is not None and shot_number != linked_job.shot_number:
                    raise ValueError("The upload shot does not match the linked task.")
                shot_number = linked_job.shot_number
            expected_asset_type = str(linked_job.input.get("expected_asset_type") or "")
            if expected_asset_type and asset_type != expected_asset_type:
                raise ValueError(
                    f"The linked task expects {expected_asset_type}, not {asset_type}."
                )
            expected_line = linked_job.input.get("line_id")
            expected_line_number = (
                int(expected_line) if expected_line not in (None, "") else None
            )
            expected_cue_id = str(linked_job.input.get("cue_id") or "")
            if expected_asset_type in {"voice", "sfx", "music"}:
                if line_number is not None and line_number != expected_line_number:
                    raise ValueError(
                        "The upload line does not match the linked audio task."
                    )
                if cue_id and cue_id != expected_cue_id:
                    raise ValueError(
                        "The upload cue does not match the linked audio task."
                    )
                if expected_line_number is None and line_number is not None:
                    raise ValueError(
                        "The linked audio task does not expect a voice line."
                    )
                if not expected_cue_id and cue_id:
                    raise ValueError(
                        "The linked audio task does not expect a sound cue."
                    )
            if line_number is None:
                line_number = expected_line_number
            if not cue_id:
                cue_id = expected_cue_id
            expected_tokens = {
                "reference": ("image", "reference"),
                "storyboard": ("image", "storyboard"),
                "video_clip": ("video",),
                "voice": ("voice", "audio"),
                "sfx": ("sfx", "audio"),
                "music": ("music", "audio"),
                "export": ("render", "export"),
            }.get(asset_type, ())
            job_role = f"{linked_job.kind}:{linked_job.stage}".lower()
            if expected_tokens and not any(token in job_role for token in expected_tokens):
                raise ValueError("The linked task kind does not match this asset type.")
            attempts = self.job_store.list_attempts(job_id)
            linked_attempt = attempts[-1] if attempts else None

        project = project_dir(self.workspace_root, slug)
        if not project.exists():
            raise FileNotFoundError(f"Project does not exist: {project}")
        staged = stage_upload(
            self.workspace_root,
            asset_type=asset_type,
            filename=filename,
            content_type=self.headers.get("Content-Type", ""),
            declared_length=declared_length,
            stream=self.rfile,
        )
        try:
            with project_lock(project):
                assert_project_revision(project, revision)
                result = import_asset(
                    project,
                    staged.path,
                    asset_type,
                    candidate_id=candidate_id,
                    provider=(
                        str(linked_job.input.get("target_provider") or linked_job.input.get("target_site") or linked_job.provider)
                        if linked_job is not None
                        else str(query.get("provider", ["browser_upload"])[0])
                    ),
                    model=(
                        linked_job.model
                        if linked_job is not None
                        else str(query.get("model", [""])[0])
                    ),
                    settings=linked_job.settings if linked_job is not None else {},
                    job_id=job_id,
                    request_id=(
                        str(linked_job.output.get("request_id") or linked_job.input.get("request_id") or "")
                        if linked_job is not None
                        else str(query.get("request_id", [""])[0])
                    ),
                    remote_id=(
                        linked_job.remote_id
                        if linked_job is not None
                        else str(query.get("remote_id", [""])[0])
                    ),
                    attempt_number=(
                        linked_attempt.attempt_number
                        if linked_attempt is not None
                        else optional_integer("attempt")
                    ),
                    input_hash=(
                        linked_job.input_hash
                        if linked_job is not None
                        else str(query.get("input_hash", [""])[0])
                    ),
                    import_method="browser_upload",
                    notes=str(query.get("notes", [""])[0]),
                    entity=entity,
                    shot=shot_number,
                    line=line_number,
                    cue=cue_id or None,
                    label=str(query.get("label", ["rough_cut"])[0]),
                    version=None,
                    source_label=f"browser-upload:{staged.original_name}",
                    original_filename=staged.original_name,
                    mime_type=staged.content_type,
                    generated_utc=(linked_job.submitted_utc if linked_job is not None else ""),
                    sound_disposition=str(query.get("sound_disposition", ["unreviewed"])[0]),
                )
                world_entity = re.fullmatch(
                    r"world-(location|scene|prop)-([a-z0-9][a-z0-9_-]{0,63})",
                    entity or "",
                )
                if asset_type == "reference" and world_entity:
                    link_world_reference(
                        project,
                        world_entity.group(1),
                        world_entity.group(2),
                        result.candidate_id,
                        expected_revision=None,
                    )
                reconciled_job = reconcile_media_operator_job(self.workspace_root, job_id) if job_id else None
                response_revision = project_revision(project)
            response_payload = {
                    "candidate_id": result.candidate_id,
                    "version": result.version,
                    "path": result.destination.relative_to(project).as_posix(),
                    "size": staged.size,
                    "content_type": staged.content_type,
                    "provenance": result.provenance,
                    "linked_job": job_payload(reconciled_job) if reconciled_job is not None else None,
                    "revision": response_revision,
                }
            staged.path.unlink(missing_ok=True)
            self._json(response_payload, status=HTTPStatus.CREATED)
        finally:
            staged.path.unlink(missing_ok=True)

    def _start_native_audio_playback_session(
        self,
        slug: str,
        candidate_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        expected_revision = self._expected_revision(body)
        project = project_dir(self.workspace_root, slug)
        if not project.is_dir():
            raise FileNotFoundError(f"Project does not exist: {project}")
        with project_lock(project):
            assert_project_revision(project, expected_revision)
            manifest = load_asset_manifest(project)
            candidate = next(
                (
                    item
                    for item in manifest.get("candidates", [])
                    if isinstance(item, dict) and str(item.get("candidate_id") or "") == candidate_id
                ),
                None,
            )
            if candidate is None:
                raise ValueError(f"Unknown asset candidate: {candidate_id}")
            if candidate.get("asset_type") != "video_clip" or candidate.get("status") != "selected":
                raise ValueError("Playback session requires the currently selected video clip candidate.")
            media = candidate.get("media")
            if not isinstance(media, dict) or media.get("has_audio") is not True:
                raise ValueError("Playback session requires a selected video with an inspected audio stream.")
            candidate_path = str(candidate.get("path") or "").strip().replace("\\", "/")
            candidate_sha256 = str(media.get("sha256") or "").strip().casefold()
            try:
                duration = float(media.get("duration_seconds"))
            except (TypeError, ValueError) as exc:
                raise ValueError("Playback session requires a positive inspected duration.") from exc
            if (
                not candidate_path
                or not re.fullmatch(r"[0-9a-f]{64}", candidate_sha256)
                or duration <= 0
            ):
                raise ValueError("Playback session requires exact path, SHA-256, and duration media facts.")
            supplied_path = str(body.get("candidate_path") or "").strip().replace("\\", "/")
            supplied_sha256 = str(body.get("candidate_sha256") or "").strip().casefold()
            if supplied_path != candidate_path or supplied_sha256 != candidate_sha256:
                raise ValueError("Playback session target does not match the exact selected clip snapshot.")

        now = time.monotonic()
        session_id = secrets.token_urlsafe(32)
        timing_tolerance = min(0.25, max(0.02, duration * 0.03))
        # Very short clips can spend longer than their duration in localhost
        # request parsing, project locking, and AV-backed file inspection. A
        # small absolute floor keeps that latency from becoming a forged
        # "listened to completion" proof before the media element could play.
        minimum_elapsed = max(0.5, duration - timing_tolerance)
        session = {
            "session_id": session_id,
            "slug": slug,
            "candidate_id": candidate_id,
            "path": candidate_path,
            "sha256": candidate_sha256,
            "project_revision": expected_revision,
            "duration_seconds": duration,
            "minimum_elapsed_seconds": minimum_elapsed,
            "started_monotonic": now,
        }
        with self.native_audio_playback_lock:
            self._purge_native_audio_playback_sessions(now)
            self.native_audio_playback_sessions[session_id] = session
        return {
            key: session[key]
            for key in (
                "session_id",
                "candidate_id",
                "path",
                "sha256",
                "project_revision",
                "duration_seconds",
                "minimum_elapsed_seconds",
            )
        }

    def _validate_native_audio_playback_session(
        self,
        slug: str,
        candidate_id: str,
        expected_revision: str,
        proof: Any,
    ) -> dict[str, Any]:
        if not isinstance(proof, dict):
            raise ValueError("playback_proof from a server-issued localhost playback session is required.")
        session_id = str(proof.get("session_id") or "").strip()
        now = time.monotonic()
        with self.native_audio_playback_lock:
            self._purge_native_audio_playback_sessions(now)
            stored = self.native_audio_playback_sessions.get(session_id)
            session = dict(stored) if isinstance(stored, dict) else None
        if session is None:
            raise ValueError("Playback session is unknown, expired, or already consumed. Replay the exact clip.")
        project = project_dir(self.workspace_root, slug)
        try:
            assert_project_revision(project, expected_revision)
        except RevisionConflict:
            self._consume_native_audio_playback_session(session_id)
            raise
        expected_identity = {
            "slug": slug,
            "candidate_id": candidate_id,
            "path": str(proof.get("path") or "").strip().replace("\\", "/"),
            "sha256": str(proof.get("sha256") or "").strip().casefold(),
            "project_revision": expected_revision,
        }
        if any(str(session.get(field) or "") != expected for field, expected in expected_identity.items()):
            raise ValueError("Playback session does not match the exact selected clip path, hash, candidate, or revision.")
        elapsed = now - float(session["started_monotonic"])
        minimum_elapsed = float(session["minimum_elapsed_seconds"])
        if elapsed < minimum_elapsed:
            raise ValueError(
                f"Playback session is premature ({elapsed:.3f}s elapsed; {minimum_elapsed:.3f}s required)."
            )
        return proof

    def _consume_native_audio_playback_session(self, session_id: str) -> None:
        with self.native_audio_playback_lock:
            self.native_audio_playback_sessions.pop(session_id, None)

    def _purge_native_audio_playback_sessions(self, now: float) -> None:
        expired = [
            session_id
            for session_id, session in self.native_audio_playback_sessions.items()
            if now - float(session.get("started_monotonic") or 0) > 1800
        ]
        for session_id in expired:
            self.native_audio_playback_sessions.pop(session_id, None)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            # Navigation/closing a tab cancels fetches. There is no connected
            # client to receive a second error response; the worker is unaffected.
            self.close_connection = True
            return
        if isinstance(exc, ApiError):
            self._json({"error": exc.message}, status=exc.status)
            return
        if isinstance(exc, FileNotFoundError):
            self._json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        if isinstance(exc, RevisionConflict):
            self._json(
                {
                    "error": str(exc),
                    "expected_revision": exc.expected,
                    "current_revision": exc.actual,
                },
                status=HTTPStatus.CONFLICT,
            )
            return
        if isinstance(exc, AssetCleanupBlocked):
            self._json(
                {"error": str(exc), "failures": exc.failures},
                status=HTTPStatus.CONFLICT,
            )
            return
        if isinstance(exc, InvalidJobTransition):
            self._json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            return
        if isinstance(exc, PlanningValidationError):
            self._json(
                {"error": str(exc), "issues": list(exc.issues)},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if isinstance(exc, FileExistsError):
            self._json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            return
        if isinstance(exc, zipfile.BadZipFile):
            self._json({"error": "Uploaded file is not a valid ZIP bundle."}, status=HTTPStatus.BAD_REQUEST)
            return
        if isinstance(exc, PermissionError):
            self._json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return
        if isinstance(exc, StorageFullError):
            self._json({"error": str(exc)}, status=HTTPStatus.INSUFFICIENT_STORAGE)
            return
        if isinstance(exc, KeyError):
            self._json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            return
        if isinstance(exc, (ValueError, json.JSONDecodeError)):
            self._json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        self.log_error("Unhandled dashboard error: %s", exc)
        self._json({"error": "Internal dashboard error."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
