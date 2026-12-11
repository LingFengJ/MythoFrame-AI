"""Restart-safe local worker for durable MythoFrame jobs."""

from __future__ import annotations

import hashlib
import threading
import traceback
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from mythoframe.application import create_stage_request, request_payload
from mythoframe.assets import asset_path
from mythoframe.demo_fixture import create_fixture_image, create_fixture_video, render_fixture
from mythoframe.editing import render_project_rough_cut
from mythoframe.jobs import InvalidJobTransition, Job, JobStore
from mythoframe.manual_queue import is_ready, list_completed, list_pending
from mythoframe.media import (
    SOUND_DISPOSITIONS,
    import_asset,
    load_asset_manifest,
    write_asset_manifest,
)
from mythoframe.operator_media import cancel_media_handoff, create_media_handoff
from mythoframe.project import project_dir
from mythoframe.power import IdleSleepGuard, local_computation_pending
from mythoframe.provider_runtime import CollectedArtifact, ProviderRegistry, redact_log_text
from mythoframe.provider_profiles import DEFAULT_PROVIDER_PROFILE
from mythoframe.storage import atomic_copy_file, atomic_write_bytes, project_lock
from mythoframe.uploads import StagedUpload, stage_provider_artifact, validate_candidate_id


@dataclass(frozen=True)
class AdapterResult:
    state: str
    output: dict[str, object]
    event_type: str = "completed"
    remote_id: str | None = None
    actual_cost_amount: float | None = None
    attempt_metadata: dict[str, object] | None = None


class LocalWorker:
    """One local worker thread with leases and deterministic adapter dispatch."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        store: JobStore | None = None,
        worker_id: str | None = None,
        poll_seconds: float = 0.35,
        lease_seconds: float = 30.0,
        providers: ProviderRegistry | None = None,
        project_slug: str | None = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.store = store or JobStore(self.workspace_root)
        self.worker_id = worker_id or f"local-{uuid.uuid4().hex[:12]}"
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.providers = providers or ProviderRegistry(self.workspace_root)
        self.project_slug = str(project_slug or "").strip() or None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._idle_sleep_guard = IdleSleepGuard()
        self._active_operations: set[str] = set()
        self._active_operations_lock = threading.Lock()

    def operation_active(self, job_id: str) -> bool:
        with self._active_operations_lock:
            return job_id in self._active_operations

    def _attempt_cancelled(self, job: Job) -> bool:
        current = self.store.get_job(job.id)
        return self._stop.is_set() or current.state not in {"running", "collecting"} or current.attempt_count != job.attempt_count

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.store.migrate()
        self._recover_replay_safe_local_work()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"mythoframe-worker-{self.worker_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def run_once(self) -> Job | None:
        self._recover_replay_safe_local_work()
        self.reconcile_waiting_requests()
        self._idle_sleep_guard.set_active(
            local_computation_pending(
                self.store.list_jobs(project_slug=self.project_slug, limit=1000)
            )
        )
        job = self.store.lease_next_external(
            self.worker_id,
            lease_seconds=self.lease_seconds,
            project_slug=self.project_slug,
        )
        if job is not None:
            return self._run_leased(job, self._poll_external, external_poll=True)
        job = self.store.lease_next(
            self.worker_id,
            lease_seconds=self.lease_seconds,
            project_slug=self.project_slug,
        )
        if job is None:
            return None
        return self._run_leased(job, self._execute)

    def _recover_replay_safe_local_work(self) -> None:
        """Resume only side-effect-free local planning after an expired lease."""

        for job in self.store.recover_interrupted():
            if (
                job.state == "interrupted"
                and job.provider in {"local_ollama", "local_bonsai"}
                and job.kind == "local:plan_and_queue"
                and not job.remote_id
                and not job.submission_uncertain
            ):
                self.store.retry_job(job.id)

    def _run_leased(
        self,
        job: Job,
        operation: Callable[[Job], AdapterResult],
        *,
        external_poll: bool = False,
    ) -> Job:
        heartbeat_stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat_until_stopped,
            args=(job.id, heartbeat_stop),
            name=f"mythoframe-heartbeat-{job.id[:8]}",
            daemon=True,
        )
        heartbeat.start()
        with self._active_operations_lock:
            self._active_operations.add(job.id)
        try:
            result = operation(job)
            current = self.store.get_job(job.id)
            if current.state == "cancelled":
                self._archive_cancelled_operator_handoff(current)
                if result.remote_id:
                    reconciled = self.store.record_cancelled_remote(
                        job.id,
                        remote_id=result.remote_id,
                        output=result.output,
                    )
                    return self._cancel_remote_submission(reconciled)
                return current
            return self.store.transition(
                job.id,
                result.state,
                worker_id=self.worker_id,
                event_type=result.event_type,
                output=result.output,
                remote_id=result.remote_id,
                actual_cost_amount=result.actual_cost_amount,
                attempt_metadata=result.attempt_metadata,
            )
        except Exception as exc:
            message = redact_log_text(f"{type(exc).__name__}: {exc}")
            try:
                current = self.store.get_job(job.id)
                if (
                    not external_poll
                    and current.submission_started_utc
                    and not current.remote_id
                ):
                    current = self.store.mark_submission_uncertain(
                        job.id,
                        reason_code=f"provider_submit_exception:{type(exc).__name__}",
                    )
                if external_poll and isinstance(exc, TimeoutError):
                    return self.store.transition(
                        job.id,
                        "waiting_external",
                        worker_id=self.worker_id,
                        event_type="external_poll_deferred",
                        error=message,
                        output=job.output,
                        payload={"exception": type(exc).__name__},
                        attempt_metadata={"retryable": True, "error": message},
                    )
                return self.store.transition(
                    job.id,
                    "failed",
                    worker_id=self.worker_id,
                    event_type="adapter_failed",
                    error=message,
                    payload={
                        "exception": type(exc).__name__,
                        "traceback": redact_log_text(traceback.format_exc(limit=8)),
                    },
                    attempt_metadata={
                        "retryable": (
                            _uncertain_retry_safe(current.settings)
                            if current.submission_uncertain
                            else isinstance(exc, TimeoutError)
                        ),
                        "submission_uncertain": current.submission_uncertain,
                        "error": message,
                    },
                )
            except InvalidJobTransition:
                return self.store.get_job(job.id)
        finally:
            with self._active_operations_lock:
                self._active_operations.discard(job.id)
            heartbeat_stop.set()
            heartbeat.join(timeout=1.0)

    def reconcile_waiting_requests(self) -> list[Job]:
        completed: list[Job] = []
        for job in self.store.list_jobs(
            states=("waiting_for_user",),
            project_slug=self.project_slug,
            limit=1000,
        ):
            request_id = str(job.output.get("request_id") or "")
            if not request_id:
                continue
            path = project_dir(self.workspace_root, job.project_slug)
            pending_record = next(
                (record for record in list_pending(path) if record.request_id == request_id),
                None,
            )
            if pending_record is not None and is_ready(pending_record.response_path):
                # A ready response remains a human approval gate. The Review UI
                # or CLI must explicitly collect it before canonical application.
                continue
            completed_record = next(
                (record for record in list_completed(path) if record.request_id == request_id),
                None,
            )
            output_path = path / "outputs" / job.kind.removeprefix("stage:") / f"{request_id}.md"
            if completed_record is not None and output_path.exists():
                completed.append(
                    self.store.transition(
                        job.id,
                        "succeeded",
                        event_type="response_reconciled",
                        output={
                            **job.output,
                            "output_path": output_path.relative_to(path).as_posix(),
                            "replayed": True,
                        },
                    )
                )
        return completed

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                job = self.run_once()
                if job is None:
                    self._wake.wait(self.poll_seconds)
                    self._wake.clear()
                else:
                    # Keep the same power request through external polling
                    # gaps; releasing it between polls can immediately sleep
                    # a Modern Standby laptop whose idle timer has expired.
                    self._stop.wait(self._next_loop_delay(job))
        finally:
            self._idle_sleep_guard.close()

    def _next_loop_delay(self, job: Job) -> float:
        return (
            max(5.0, self.poll_seconds)
            if job.provider == "local_minimax_h3"
            and job.state == "waiting_external"
            else self.poll_seconds
        )

    def _heartbeat_until_stopped(self, job_id: str, stopped: threading.Event) -> None:
        interval = max(0.05, self.lease_seconds / 3)
        while not stopped.wait(interval):
            try:
                self.store.heartbeat(
                    job_id,
                    self.worker_id,
                    lease_seconds=self.lease_seconds,
                )
            except Exception:
                return

    def _execute(self, job: Job) -> AdapterResult:
        project_path = project_dir(self.workspace_root, job.project_slug)
        if not project_path.exists():
            raise FileNotFoundError(f"Project does not exist: {project_path}")

        if job.provider in {"local_ollama", "local_bonsai", "codex_director"} and job.kind == "local:plan_and_queue":
            from mythoframe.local_studio import run_local_plan

            output = run_local_plan(self.workspace_root, project_path, job.input,
                                    cancelled=lambda: self._attempt_cancelled(job))
            return AdapterResult(
                "succeeded",
                output,
                (
                    "local_plan_completed_and_media_queued"
                    if output.get("queued_video_jobs")
                    else "local_plan_completed"
                ),
            )

        if job.kind == "local:image_tool":
            from mythoframe.image_tools import run_image_tool
            return AdapterResult("succeeded", run_image_tool(self.workspace_root, project_path, job,
                                 cancelled=lambda: self._attempt_cancelled(job)))

        if job.kind == "local:voice_tool":
            from mythoframe.voice_tools import run
            return AdapterResult("succeeded", run(self.workspace_root, project_path, job,
                                 cancelled=lambda: self._attempt_cancelled(job)), "voice_candidates_created")

        if job.kind == "local:storyboard_preflight":
            from mythoframe.studio import run_storyboards
            return AdapterResult("succeeded", run_storyboards(self.workspace_root, project_path, job, cancelled=lambda: self._attempt_cancelled(job)))

        if job.kind == "local:assemble_preview":
            from mythoframe.local_studio import run_local_preview

            return AdapterResult(
                "succeeded",
                run_local_preview(
                    self.workspace_root,
                    project_path,
                    job.input,
                    job_id=job.id,
                ),
                "local_automatic_preview_completed",
            )

        if job.provider in {"manual_file", "codex_web"} and job.kind.startswith("stage:"):
            stage = job.kind.split(":", 1)[1]
            request_id = f"job-{job.id}_{stage}"
            existing = next(
                (record for record in (*list_pending(project_path), *list_completed(project_path)) if record.request_id == request_id),
                None,
            )
            if existing is None:
                existing = create_stage_request(
                    self.workspace_root,
                    job.project_slug,
                    stage,
                    mode=job.provider,
                    provider_profile=str(job.input.get("provider_profile") or DEFAULT_PROVIDER_PROFILE),
                    target_site=str(job.input.get("target_site") or ""),
                    target_model=str(job.input.get("target_model") or ""),
                    operator_notes=str(job.input.get("operator_notes") or ""),
                    request_id=request_id,
                )
            return AdapterResult(
                "waiting_for_user",
                request_payload(existing, is_ready(existing.response_path)),
                "operator_handoff_created",
            )

        if job.provider in {"manual_file", "codex_web"} and job.kind.startswith("asset:"):
            handoff = create_media_handoff(project_path, job)
            handoff_id = str(handoff["handoff_id"])
            return AdapterResult(
                "waiting_for_user",
                {
                    "handoff_id": handoff_id,
                    "request_path": f"requests/pending/{handoff_id}.handoff.md",
                    "metadata_path": f"requests/pending/{handoff_id}.handoff.json",
                    "candidate_count": handoff["candidate_count"],
                    "target": handoff["target"],
                    "message": "Operator packet ready; no provider action was taken.",
                },
                "media_operator_handoff_created",
            )

        try:
            provider = self.providers.external(job.provider)
        except KeyError:
            provider = None
        if provider is not None:
            return self._submit_external(job, provider)

        if job.provider == "demo_fixture" and job.kind == "fixture_image":
            return AdapterResult(
                "succeeded",
                create_fixture_image(project_path, int(job.input["shot_number"]), job_id=job.id),
                "fixture_image_imported",
            )
        if job.provider == "demo_fixture" and job.kind == "fixture_video":
            return AdapterResult(
                "succeeded",
                create_fixture_video(project_path, int(job.input["shot_number"]), job_id=job.id),
                "fixture_video_imported",
            )
        if job.provider == "demo_fixture" and job.kind == "fixture_render":
            return AdapterResult(
                "succeeded",
                render_fixture(project_path, job_id=job.id),
                "fixture_rough_cut_rendered",
            )
        if job.provider == "local_renderer" and job.kind == "rough_cut_render":
            return AdapterResult(
                "succeeded",
                render_project_rough_cut(
                    project_path,
                    job_id=job.id,
                    expected_revision=str(job.input.get("project_revision") or ""),
                    input_hash=job.input_hash,
                    edit_plan_sha256=str(job.input.get("edit_plan_sha256") or ""),
                    output_version=int(job.input.get("output_version") or 1),
                    render_settings=(
                        job.input.get("render_settings")
                        if isinstance(job.input.get("render_settings"), dict)
                        else {}
                    ),
                ),
                "rough_cut_rendered",
            )
        raise ValueError(f"No adapter for provider={job.provider!r}, kind={job.kind!r}.")

    def _submit_external(self, job: Job, provider: object) -> AdapterResult:
        # Treat the durable ledger—not the in-memory job or provider adapter—as
        # authoritative. This guard runs before reconciliation or submit I/O,
        # while mark_submission_started repeats it in the final write boundary.
        settings = provider.settings
        job = self.store.require_provider_submission_authorized(
            job.id,
            self.worker_id,
            provider_paid=bool(settings.paid),
        )
        if not settings.credential_present:
            raise RuntimeError(f"Credential is not configured for {job.provider}.")

        if job.submission_uncertain:
            if settings.supports_submission_reconciliation:
                reconciled = provider.reconcile_submission(
                    idempotency_key=job.idempotency_key,
                )
                if reconciled is not None:
                    return AdapterResult(
                        "waiting_external",
                        {
                            **job.output,
                            "progress": 0.0,
                            "message": "Reconciled an earlier provider submission.",
                            "submission_replayed": True,
                            "submission_reconciled": True,
                        },
                        "external_submission_reconciled",
                        remote_id=reconciled.remote_id,
                        attempt_metadata={"replayed": True, "reconciled": True},
                    )
            if not settings.uncertain_submission_retry_safe:
                approval = "fresh approved job" if job.requires_approval else "fresh job"
                raise InvalidJobTransition(
                    "The provider cannot safely replay or reconcile the uncertain submission. "
                    f"Create a {approval} with a new retry reason."
                )

        self.store.mark_submission_started(
            job.id,
            self.worker_id,
            idempotent_submit=settings.idempotent_submit,
            supports_reconciliation=settings.supports_submission_reconciliation,
            provider_paid=bool(settings.paid),
        )
        submission = provider.submit(
            idempotency_key=job.idempotency_key,
            input=job.input,
        )
        return AdapterResult(
            "waiting_external",
            {
                **job.output,
                "progress": 0.0,
                "message": "Submitted to external provider.",
                "submission_replayed": submission.replayed,
            },
            "external_submitted",
            remote_id=submission.remote_id,
            attempt_metadata={"replayed": submission.replayed},
        )

    def _poll_external(self, job: Job) -> AdapterResult:
        provider = self.providers.external(job.provider)
        poll = provider.poll(job.remote_id)
        if poll.state == "pending":
            return AdapterResult(
                "waiting_external",
                {
                    **job.output,
                    "progress": poll.progress,
                    "message": poll.message,
                },
                "external_progress",
                attempt_metadata={"progress": poll.progress},
            )
        if poll.state == "failed":
            raise RuntimeError(poll.message or "External provider failed.")
        collected = provider.collect(job.remote_id)
        if collected.output.get("malformed"):
            raise ValueError("External provider returned malformed output.")
        imported_artifacts = self._import_collected_artifacts(job, collected.artifacts)
        artifact_output: dict[str, object] = {}
        if imported_artifacts:
            artifact_output = {
                "artifact_candidate_ids": [
                    str(item["candidate_id"]) for item in imported_artifacts
                ],
                "collected_artifacts": imported_artifacts,
            }
        return AdapterResult(
            "succeeded",
            {
                **job.output,
                **collected.output,
                **artifact_output,
                "progress": 1.0,
                "message": "Collected",
            },
            "external_collected",
            actual_cost_amount=collected.actual_cost_amount,
            attempt_metadata={
                "actual_cost_amount": collected.actual_cost_amount,
                "artifact_candidate_ids": artifact_output.get(
                    "artifact_candidate_ids", []
                ),
            },
        )

    def _import_collected_artifacts(
        self,
        job: Job,
        artifacts: tuple[CollectedArtifact, ...],
    ) -> list[dict[str, object]]:
        if not artifacts:
            return []
        requested_candidates = job.input.get("candidate_count", job.candidate_limit)
        if (
            not isinstance(requested_candidates, int)
            or isinstance(requested_candidates, bool)
            or requested_candidates < 1
        ):
            raise ValueError("Approved job candidate_count must be a positive integer.")
        approved_limit = min(job.candidate_limit, requested_candidates)
        if len(artifacts) > approved_limit:
            raise ValueError(
                f"Provider returned {len(artifacts)} artifacts, above the "
                f"approved candidate count of {approved_limit}."
            )
        project_path = project_dir(self.workspace_root, job.project_slug)
        if not project_path.exists():
            raise FileNotFoundError(f"Project does not exist: {project_path}")

        seen_candidate_ids: set[str] = set()
        for artifact in artifacts:
            self._validate_collected_artifact(job, artifact)
            candidate_id = validate_candidate_id(artifact.candidate_id)
            if candidate_id in seen_candidate_ids:
                raise ValueError(
                    f"Provider returned duplicate artifact candidate_id: {candidate_id}"
                )
            seen_candidate_ids.add(candidate_id)

        staged: list[StagedUpload] = []
        try:
            for artifact in artifacts:
                staged.append(
                    stage_provider_artifact(
                        project_path,
                        inbox_key=job.id,
                        candidate_id=artifact.candidate_id,
                        asset_type=artifact.asset_type,
                        filename=artifact.filename,
                        content_type=artifact.content_type,
                        source_path=artifact.source_path,
                    )
                )
            with project_lock(project_path):
                return self._preflight_and_import_artifacts(
                    project_path,
                    job,
                    artifacts,
                    tuple(staged),
                )
        finally:
            self._cleanup_provider_inbox(project_path, job.id, staged)

    def _preflight_and_import_artifacts(
        self,
        project_path: Path,
        job: Job,
        artifacts: tuple[CollectedArtifact, ...],
        staged: tuple[StagedUpload, ...],
    ) -> list[dict[str, object]]:
        manifest_path = project_path / "asset_manifest.json"
        manifest_existed = manifest_path.is_file()
        original_manifest = manifest_path.read_bytes() if manifest_existed else b""
        manifest = load_asset_manifest(project_path)
        candidates = {
            str(candidate.get("candidate_id") or ""): candidate
            for candidate in manifest.get("candidates", [])
            if isinstance(candidate, dict)
        }
        recorded_paths = {
            str(candidate.get("path") or "")
            for candidate in candidates.values()
            if str(candidate.get("path") or "")
        }
        plans: list[
            tuple[
                CollectedArtifact,
                StagedUpload,
                Path,
                dict[str, object] | None,
            ]
        ] = []
        planned_destinations: set[Path] = set()

        for original_artifact, staged_item in zip(artifacts, staged, strict=True):
            artifact = original_artifact
            existing = candidates.get(artifact.candidate_id)
            if existing is not None:
                # A previous import may have advanced the version because a
                # concurrently queued artifact claimed the frozen path first.
                # Candidate identity and provenance remain the replay anchor.
                artifact = replace(
                    artifact,
                    version=int(existing.get("version") or artifact.version),
                )
            shot_number = (
                artifact.shot_number
                if artifact.shot_number is not None
                else job.shot_number
            )
            while True:
                destination = asset_path(
                    project_path,
                    artifact.asset_type,
                    project_slug=project_path.name,
                    entity=artifact.entity or None,
                    shot=shot_number,
                    line=artifact.line_id,
                    cue=artifact.cue_id or None,
                    label=artifact.label,
                    version=artifact.version,
                    ext=Path(artifact.filename).suffix.removeprefix("."),
                ).resolve()
                if not destination.is_relative_to(project_path.resolve()):
                    raise ValueError("Provider artifact destination escaped the project.")
                relative_destination = destination.relative_to(project_path).as_posix()
                occupied_by_batch = destination in planned_destinations
                occupied_by_record = relative_destination in recorded_paths
                if existing is not None or not (occupied_by_batch or occupied_by_record or destination.exists()):
                    break
                if destination.exists() and not occupied_by_record:
                    raise FileExistsError(
                        f"Provider artifact destination already exists without its "
                        f"candidate record: {destination}"
                    )
                if artifact.version >= 999:
                    raise FileExistsError(
                        "Provider artifact has no available canonical version below v999."
                    )
                # Version reservations are frozen when work is queued, while
                # imports can finish in a different order. A recorded artifact
                # (or another artifact in this atomic batch) may therefore own
                # the requested version. Advance deterministically under the
                # project lock instead of overwriting either candidate.
                artifact = replace(artifact, version=artifact.version + 1)
            if destination in planned_destinations:
                raise ValueError(
                    f"Provider artifacts resolve to the same canonical path: {destination}"
                )
            planned_destinations.add(destination)

            if existing is not None:
                self._validate_existing_provider_import(
                    project_path,
                    job,
                    artifact,
                    staged_item,
                    destination,
                    existing,
                )
            elif destination.exists():
                raise FileExistsError(
                    f"Provider artifact destination already exists without its "
                    f"candidate record: {destination}"
                )
            plans.append((artifact, staged_item, destination, existing))

        new_destinations = [
            destination
            for _artifact, _staged_item, destination, existing in plans
            if existing is None
        ]
        if not new_destinations:
            return [
                {
                    "candidate_id": artifact.candidate_id,
                    "asset_type": artifact.asset_type,
                    "path": str(existing.get("path") or ""),
                    "mime_type": staged_item.content_type,
                    "bytes": staged_item.size,
                    "reused": True,
                }
                for artifact, staged_item, _destination, existing in plans
                if existing is not None
            ]

        try:
            transaction_parent = staged[0].path.parent
            with TemporaryDirectory(
                prefix=".collect-transaction-",
                dir=transaction_parent,
            ) as raw_transaction:
                transaction_project = Path(raw_transaction) / project_path.name
                transaction_project.mkdir(parents=True)
                if manifest_existed:
                    atomic_write_bytes(
                        transaction_project / "asset_manifest.json",
                        original_manifest,
                    )

                temporary_results: dict[str, object] = {}
                for artifact, staged_item, _destination, existing in plans:
                    if existing is not None:
                        continue
                    shot_number = (
                        artifact.shot_number
                        if artifact.shot_number is not None
                        else job.shot_number
                    )
                    temporary_results[artifact.candidate_id] = import_asset(
                        transaction_project,
                        staged_item.path,
                        artifact.asset_type,
                        candidate_id=artifact.candidate_id,
                        provider=job.provider,
                        model=job.model
                        or self.providers.external(job.provider).settings.model,
                        settings={
                            **job.settings,
                            **(
                                artifact.provenance_settings
                                if isinstance(artifact.provenance_settings, dict)
                                else {}
                            ),
                        },
                        job_id=job.id,
                        request_id=artifact.request_id
                        or str(job.input.get("request_id") or ""),
                        remote_id=job.remote_id,
                        attempt_number=job.attempt_count,
                        input_hash=job.input_hash,
                        import_method="provider_collect",
                        notes=artifact.notes,
                        entity=artifact.entity or None,
                        shot=shot_number,
                        line=artifact.line_id,
                        cue=artifact.cue_id or None,
                        label=artifact.label,
                        version=artifact.version,
                        ext=Path(artifact.filename).suffix.removeprefix("."),
                        source_label=(
                            f"provider:{job.provider}/{job.remote_id}/{artifact.filename}"
                        ),
                        original_filename=artifact.filename,
                        mime_type=staged_item.content_type,
                        generated_utc=artifact.generated_utc,
                        sound_disposition=artifact.sound_disposition,
                    )

                committed_manifest = load_asset_manifest(transaction_project)
                for artifact, _staged_item, destination, existing in plans:
                    if existing is None:
                        temporary_result = temporary_results[artifact.candidate_id]
                        atomic_copy_file(
                            temporary_result.destination,
                            destination,
                        )
                # The manifest is the transaction commit marker. Readers cannot
                # observe a partial candidate set: every canonical file exists
                # before this one atomic replacement publishes the whole batch.
                write_asset_manifest(project_path, committed_manifest)

            imported: list[dict[str, object]] = []
            for artifact, staged_item, destination, existing in plans:
                imported.append(
                    {
                        "candidate_id": artifact.candidate_id,
                        "asset_type": artifact.asset_type,
                        "path": (
                            str(existing.get("path") or "")
                            if existing is not None
                            else destination.relative_to(project_path).as_posix()
                        ),
                        "mime_type": staged_item.content_type,
                        "bytes": staged_item.size,
                        "reused": existing is not None,
                    }
                )
            return imported
        except BaseException as exc:
            rollback_errors: list[str] = []
            for destination in reversed(new_destinations):
                try:
                    destination.unlink(missing_ok=True)
                except OSError as rollback_exc:
                    rollback_errors.append(
                        f"could not remove {destination}: {rollback_exc}"
                    )
            try:
                if manifest_existed:
                    atomic_write_bytes(manifest_path, original_manifest)
                else:
                    manifest_path.unlink(missing_ok=True)
            except OSError as rollback_exc:
                rollback_errors.append(
                    f"could not restore {manifest_path}: {rollback_exc}"
                )
            self._prune_empty_asset_directories(project_path, new_destinations)
            if rollback_errors:
                detail = "; ".join(rollback_errors)
                raise RuntimeError(
                    "Provider artifact import failed and its rollback was incomplete: "
                    f"{detail}"
                ) from exc
            raise

    @staticmethod
    def _validate_collected_artifact(job: Job, artifact: object) -> None:
        if not isinstance(artifact, CollectedArtifact):
            raise TypeError(
                "External provider collections must contain CollectedArtifact records."
            )
        if not isinstance(artifact.source_path, Path):
            raise TypeError("CollectedArtifact.source_path must be a pathlib.Path.")
        if not artifact.source_path.is_absolute():
            raise ValueError("Collected artifact source paths must be absolute.")
        for name in (
            "asset_type",
            "filename",
            "content_type",
            "candidate_id",
            "entity",
            "cue_id",
            "label",
            "request_id",
            "notes",
            "generated_utc",
            "sound_disposition",
        ):
            if not isinstance(getattr(artifact, name), str):
                raise TypeError(f"CollectedArtifact.{name} must be a string.")
        if not isinstance(artifact.version, int) or isinstance(artifact.version, bool):
            raise TypeError("CollectedArtifact.version must be an integer.")
        if artifact.version < 1 or artifact.version > 999:
            raise ValueError("CollectedArtifact.version must be between 1 and 999.")
        for name in ("shot_number", "line_id"):
            value = getattr(artifact, name)
            if value is not None and (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 1
                or value > 999999
            ):
                raise ValueError(
                    f"CollectedArtifact.{name} must be a positive integer."
                )
        if artifact.provenance_settings is not None and not isinstance(
            artifact.provenance_settings, dict
        ):
            raise TypeError("CollectedArtifact.provenance_settings must be an object or None.")
        if (
            job.shot_number is not None
            and artifact.shot_number is not None
            and job.shot_number != artifact.shot_number
        ):
            raise ValueError(
                "Collected artifact shot_number does not match the approved job."
            )
        stage = str(
            job.input.get("stage")
            or job.stage
            or job.kind.removeprefix("external:")
        ).strip()
        stage_types = {
            "image": "storyboard",
            "storyboard": "storyboard",
            "video": "video_clip",
            "video_clip": "video_clip",
            "voice": "voice",
            "sfx": "sfx",
            "music": "music",
        }
        input_type = str(
            job.input.get("expected_asset_type")
            or job.input.get("audio_kind")
            or ""
        ).strip()
        if stage == "shot_bundle":
            if artifact.asset_type not in {"reference", "storyboard", "video_clip"}:
                raise ValueError(
                    "A local shot bundle may collect only reference, storyboard, and video_clip artifacts."
                )
            stage_type = artifact.asset_type
        else:
            stage_type = stage_types.get(stage)
        if stage_type is None and stage != "audio":
            raise ValueError(
                f"Approved provider stage {stage!r} has no collected asset contract."
            )
        if stage_type and input_type and stage_type != input_type:
            raise ValueError(
                "Approved job stage and expected_asset_type disagree."
            )
        expected_type = input_type or stage_type
        if stage == "audio" and expected_type not in {"voice", "sfx", "music"}:
            raise ValueError(
                "Approved audio jobs must declare voice, sfx, or music."
            )
        if artifact.asset_type != expected_type:
            raise ValueError(
                f"Collected artifact type {artifact.asset_type!r} does not match "
                f"approved {expected_type!r} output for stage {stage!r}."
            )

        if "line_id" in job.input and job.input.get("line_id") not in (None, ""):
            approved_line = job.input.get("line_id")
            if (
                not isinstance(approved_line, int)
                or isinstance(approved_line, bool)
                or approved_line < 1
            ):
                raise ValueError("Approved job line_id must be a positive integer.")
            if artifact.line_id != approved_line:
                raise ValueError(
                    "Collected artifact line_id does not match the approved job."
                )
        approved_cue = str(job.input.get("cue_id") or "").strip()
        if approved_cue and artifact.cue_id != approved_cue:
            raise ValueError(
                "Collected artifact cue_id does not match the approved job."
            )
        approved_request = str(job.input.get("request_id") or "").strip()
        if (
            approved_request
            and artifact.request_id
            and artifact.request_id != approved_request
        ):
            raise ValueError(
                "Collected artifact request_id does not match the approved job."
            )
        if artifact.sound_disposition not in SOUND_DISPOSITIONS:
            raise ValueError(
                "CollectedArtifact.sound_disposition is not supported."
            )

    @staticmethod
    def _prune_empty_asset_directories(
        project_path: Path,
        destinations: list[Path],
    ) -> None:
        assets_root = (project_path / "assets").resolve()
        directories = {
            parent
            for destination in destinations
            for parent in destination.resolve().parents
            if parent != assets_root and parent.is_relative_to(assets_root)
        }
        for directory in sorted(
            directories,
            key=lambda value: len(value.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass

    @staticmethod
    def _validate_existing_provider_import(
        project_path: Path,
        job: Job,
        artifact: CollectedArtifact,
        staged: StagedUpload,
        destination: Path,
        existing: dict[str, object],
    ) -> None:
        provenance = existing.get("provenance")
        if not isinstance(provenance, dict):
            raise ValueError(
                f"Existing candidate {artifact.candidate_id} has no provenance."
            )
        expected_provenance = {
            "provider_id": job.provider,
            "job_id": job.id,
            "remote_id": job.remote_id,
            "input_hash": job.input_hash,
        }
        for key, expected in expected_provenance.items():
            if str(provenance.get(key) or "") != expected:
                raise ValueError(
                    f"Candidate id collision for {artifact.candidate_id}: "
                    f"provenance {key} does not match."
                )
        expected_relative = destination.relative_to(project_path).as_posix()
        if (
            str(existing.get("asset_type") or "") != artifact.asset_type
            or str(existing.get("path") or "") != expected_relative
            or int(existing.get("version") or 0) != artifact.version
        ):
            raise ValueError(
                f"Candidate id collision for {artifact.candidate_id}: "
                "asset identity does not match."
            )
        if not destination.is_file():
            raise FileNotFoundError(
                f"Previously imported provider artifact is missing: {destination}"
            )
        if _sha256_file(staged.path) != _sha256_file(destination):
            raise ValueError(
                f"Provider replay changed bytes for candidate {artifact.candidate_id}."
            )

    @staticmethod
    def _cleanup_provider_inbox(
        project_path: Path,
        job_id: str,
        staged: list[StagedUpload],
    ) -> None:
        for staged_item in staged:
            staged_item.path.unlink(missing_ok=True)
        inbox = project_path.resolve() / "assets" / ".inbox"
        directories = (
            inbox / "provider" / job_id,
            inbox / "provider",
            inbox,
        )
        for directory in directories:
            try:
                directory.rmdir()
            except OSError:
                pass

    def cancel_job(self, job_id: str) -> Job:
        job = self.store.get_job(job_id)
        if job.remote_id and job.state == "cancelled":
            if job.output.get("provider_cancel_status") == "confirmed":
                return job
            return self._cancel_remote_submission(job)
        if job.remote_id and job.state not in {"succeeded", "failed"}:
            self.providers.external(job.provider).cancel(job.remote_id)
            cancelled = self.store.cancel_job(job_id)
            return self.store.record_provider_cancel_result(cancelled.id)
        self._archive_cancelled_operator_handoff(job)
        cancelled = self.store.cancel_job(job_id)
        self._archive_cancelled_operator_handoff(cancelled)
        return cancelled

    def _archive_cancelled_operator_handoff(self, job: Job) -> None:
        if (
            job.provider not in {"manual_file", "codex_web"}
            or not job.kind.startswith("asset:")
            or job.state in {"succeeded", "failed", "interrupted"}
        ):
            return
        role = job.kind.split(":", 1)[1]
        cancel_media_handoff(
            project_dir(self.workspace_root, job.project_slug),
            job.id,
            role,
        )

    def _cancel_remote_submission(
        self,
        job: Job,
    ) -> Job:
        """Cancel one already-recorded remote without ever requeueing its job."""

        try:
            self.providers.external(job.provider).cancel(job.remote_id)
        except Exception as exc:
            message = redact_log_text(f"{type(exc).__name__}: {exc}")
            unresolved = self.store.record_provider_cancel_result(
                job.id,
                error=message,
            )
            return unresolved
        return self.store.record_provider_cancel_result(job.id)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _uncertain_retry_safe(settings: dict[str, object]) -> bool:
    return bool(
        settings.get("idempotent_submit")
        or settings.get("supports_submission_reconciliation")
    )
