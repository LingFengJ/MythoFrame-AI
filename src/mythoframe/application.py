"""Shared application services used by the CLI and local HTTP dashboard."""

from __future__ import annotations

import json
import csv
import hashlib
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from mythoframe.manual_queue import RequestRecord, create_request, is_ready, list_completed, list_pending
from mythoframe.demo_fixture import FIXTURE_SHOTS, init_demo_fixture
from mythoframe.continuity import (
    load_continuity_review,
    record_candidate_review,
    shot_review_blockers,
)
from mythoframe.creative_attempts import load_creative_attempts
from mythoframe.editing import edit_workspace_payload, render_job_input
from mythoframe.jobs import (
    ApprovalBatch,
    InvalidJobTransition,
    Job,
    JobEvent,
    JobStore,
    approval_batch_scope,
    make_idempotency_key,
)
from mythoframe.long_fixture import init_long_sequence_fixture
from mythoframe.media import load_asset_manifest, list_asset_candidates, missing_media, set_asset_status, write_asset_manifest
from mythoframe.native_audio_identity import native_audio_bindings, shot_audio_plan_bindings
from mythoframe.medium_fixture import init_medium_sequence_fixture
from mythoframe.operator_media import complete_media_handoff
from mythoframe.planning import planning_payload
from mythoframe.pilot import init_pilot_project
from mythoframe.project import ProjectSpec, init_project, project_dir, validate_project
from mythoframe.production import (
    confirmation_covers_references,
    load_production_profile,
    shot_production_readiness,
)
from mythoframe.prompts import get_stage_spec, render_stage_prompt
from mythoframe.provider_profiles import DEFAULT_PROVIDER_PROFILE, stage_provider
from mythoframe.provider_runtime import ProviderRegistry
from mythoframe.release_readiness import record_release_quality_review
from mythoframe.schemas import GENERATION_MODES
from mythoframe.sequence_qa import sequence_qa_payload
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_bytes,
    atomic_write_text,
    project_lock,
    project_revision,
)
from mythoframe.workflow import next_stage, stage_statuses
from mythoframe.worlds import load_worlds, world_reference_lifecycle
from mythoframe.workspace_ops import project_disk_facts


EXTERNAL_MEDIA_STAGES = frozenset(("image", "video", "audio", "shot_bundle"))


@dataclass(frozen=True)
class ProjectCreationResult:
    path: Path
    written_files: tuple[Path, ...]


def create_demo_project(
    root: Path,
    slug: str = "demo-lantern",
    *,
    force: bool = False,
) -> ProjectCreationResult:
    path = init_demo_fixture(root, slug=slug, force=force)
    return ProjectCreationResult(path=path, written_files=())


def create_project(root: Path, spec: ProjectSpec, *, force: bool = False) -> ProjectCreationResult:
    written = init_project(root, spec, force=force)
    return ProjectCreationResult(path=project_dir(root, spec.slug), written_files=tuple(written))


def create_pilot_project(
    root: Path,
    slug: str = "pilot-scene",
    *,
    force: bool = False,
) -> ProjectCreationResult:
    path = init_pilot_project(root, slug=slug, force=force)
    return ProjectCreationResult(path=path, written_files=())


def create_medium_fixture_project(
    root: Path,
    slug: str = "medium-beacon",
    *,
    force: bool = False,
) -> ProjectCreationResult:
    path = init_medium_sequence_fixture(root, slug=slug, force=force)
    return ProjectCreationResult(path=path, written_files=())


def create_long_fixture_project(
    root: Path,
    slug: str = "long-beacon",
    *,
    force: bool = False,
) -> ProjectCreationResult:
    path = init_long_sequence_fixture(root, slug=slug, force=force)
    return ProjectCreationResult(path=path, written_files=())


def list_project_summaries(root: Path) -> list[dict[str, Any]]:
    # Keep project listing independent from the intentionally rich and costly
    # detail snapshot.  The local import also keeps this performance path easy
    # to audit while application.py's detail integrations continue to evolve.
    from mythoframe.project_summary import lightweight_project_summary

    projects_root = root / "projects"
    if not projects_root.exists():
        return []

    summaries: list[dict[str, Any]] = []
    for path in sorted(projects_root.iterdir(), key=lambda item: item.name.lower()):
        if not path.is_dir() or not (path / "project_bible.json").exists():
            continue
        summaries.append(lightweight_project_summary(path))
    return summaries


def project_snapshot(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")

    with project_lock(path):
        bible = _read_json(path / "project_bible.json")
        project = bible.get("project", {}) if isinstance(bible, dict) else {}
        statuses = stage_statuses(path)
        ready_count = sum(status.status == "ready" for status in statuses)
        pending = list_pending(path)
        completed = list_completed(path)
        assets = list_asset_candidates(path)
        missing = missing_media(path)
        problems = validate_project(path)
        upcoming = next_stage(path)
        revision = project_revision(path)
        production_profile = load_production_profile(path)
        shot_payloads = _shot_payloads(path, assets)
        asset_manifest = load_asset_manifest(path)
        continuity_review = load_continuity_review(path)
        planned_continuity = _read_json(path / "continuity_plan.json")
        planned_continuity_by_shot = {
            int(item.get("shot_number") or 0): item
            for item in planned_continuity.get("shots", [])
            if isinstance(item, dict)
        }
        creative_attempts = load_creative_attempts(path)
        worlds = load_worlds(path)
        for collection, card_type in (
            ("locations", "location"),
            ("scenes", "scene"),
            ("props", "prop"),
        ):
            for card in worlds[collection]:
                card["reference_lifecycle"] = world_reference_lifecycle(
                    path, card_type, card["id"]
                )
        characters_data = _read_json(path / "characters.json")
        characters = (
            characters_data.get("characters", [])
            if isinstance(characters_data.get("characters", []), list)
            else []
        )
        image_prompt_rows = _read_csv(path / "image_prompts.csv")
        continuity_ready = 0
        for shot in shot_payloads:
            if isinstance(shot.get("shot_number"), int):
                shot_number = int(shot["shot_number"])
                shot["planned_continuity"] = planned_continuity_by_shot.get(
                    shot_number, {}
                )
                reference_sets = {
                    role: media_operator_reference_snapshot(
                        path,
                        shot_number,
                        role=role,
                        require_video_source=False,
                    )["references"]
                    for role in ("image", "video")
                }
                shot["production_readiness"] = shot_production_readiness(
                    production_profile,
                    asset_manifest,
                    shot_number,
                    required_references=reference_sets,
                )
                shot["continuity_readiness"] = shot_review_blockers(
                    continuity_review,
                    asset_manifest,
                    image_prompt_rows,
                    shot_number,
                    characters=characters,
                )
                if shot["continuity_readiness"]["ready"]:
                    continuity_ready += 1

        return {
            "slug": path.name,
            "title": str(project.get("title") or path.name),
            "status": str(project.get("status") or "planning"),
            "aspect_ratio": str(project.get("aspect_ratio") or "16:9"),
            "runtime": str(project.get("runtime") or "60-90 seconds"),
            "path": str(path),
            "revision": revision,
            "progress": {"ready": ready_count, "total": len(statuses)},
            "stages": [asdict(status) for status in statuses],
            "next_stage": asdict(upcoming) if upcoming is not None else None,
            "requests": {
                "pending": [
                    request_payload(record, is_ready(record.response_path)) for record in pending
                ],
                "completed": [request_payload(record, True) for record in completed[-10:]],
            },
            "assets": {
                "count": len(assets),
                "selected": sum(asset.get("status") == "selected" for asset in assets),
                "recent": list(reversed(assets[-12:])),
                "references": [
                    asset for asset in assets if asset.get("asset_type") == "reference"
                ],
                "audio": [
                    asset
                    for asset in assets
                    if asset.get("asset_type") in {"voice", "sfx", "music"}
                ],
            },
            "shots": shot_payloads,
            "continuity_review": continuity_review,
            "planned_continuity": planned_continuity,
            "creative_attempts": creative_attempts,
            "worlds": worlds,
            "continuity": {
                "ready_shots": continuity_ready,
                "total_shots": len(shot_payloads),
                "ready": bool(shot_payloads) and continuity_ready == len(shot_payloads),
                "blockers": [
                    {
                        **blocker,
                        "shot_number": shot.get("shot_number", ""),
                    }
                    for shot in shot_payloads
                    for blocker in shot.get("continuity_readiness", {}).get("blockers", [])
                ],
            },
            "edit": edit_workspace_payload(path),
            "sequence_qa": sequence_qa_payload(path),
            "production_profile": production_profile,
            "disk": project_disk_facts(path),
            "missing_media": [
                {"source": item.source, "field": item.field, "path": str(item.path)}
                for item in missing
            ],
            "validation": {"ok": not problems, "problems": problems},
        }


def accept_project_release_quality(
    root: Path,
    slug: str,
    *,
    accepted: bool,
    checks: dict[str, Any],
    reviewer: str = "",
    notes: str = "",
    expected_revision: str | None,
) -> dict[str, Any]:
    """Record the human release decision only after technical QA passes."""

    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    qa = sequence_qa_payload(path)
    if not qa["objective_checks_passed"]:
        raise ValueError(
            "Technical sequence QA must pass before human release acceptance."
        )
    result = record_release_quality_review(
        path,
        accepted=accepted,
        checks=checks,
        reviewer=reviewer,
        notes=notes,
        expected_revision=expected_revision,
    )
    refreshed = sequence_qa_payload(path)
    return {
        **result,
        "release_readiness": refreshed["release_readiness"],
    }


def enqueue_media_operator_job(
    root: Path,
    slug: str,
    *,
    role: str,
    shot_number: int,
    mode: str = "manual_file",
    target: dict[str, Any] | None = None,
    audio_item: dict[str, Any] | None = None,
    destination_rights_confirmed: bool = False,
    rights_confirmation: dict[str, Any] | None = None,
    expected_revision: str | None = None,
) -> Job:
    """Snapshot one canonical shot into a durable, no-submit operator task."""

    if role not in {"image", "video", "audio"}:
        raise ValueError("Media role must be image, video, or audio.")
    if mode not in {"manual_file", "codex_web"}:
        raise ValueError("Media operator mode must be manual_file or codex_web.")
    if shot_number < 1:
        raise ValueError("shot_number must be positive.")
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    configuration = dict(target or {})
    audio_selection = dict(audio_item or {})
    settings = configuration.get("settings", {})
    if not isinstance(settings, dict):
        raise ValueError("Media target settings must be a JSON object.")

    with project_lock(path):
        assert_project_revision(path, expected_revision)
        shots = _shot_payloads(path, list_asset_candidates(path))
        shot = next((item for item in shots if item.get("shot_number") == shot_number), None)
        if shot is None:
            raise ValueError(f"Unknown shot number: {shot_number}")
        selected_images = [
            item
            for item in shot["candidates"]
            if item.get("asset_type") == "storyboard" and item.get("status") == "selected"
        ]
        source_image = ""
        if role == "video":
            if len(selected_images) != 1:
                raise ValueError(
                    "Prepare video only after exactly one storyboard candidate is selected for this shot."
                )
            source_image = str(selected_images[0].get("path") or "")
        image_row = shot.get("image", {}) if isinstance(shot.get("image"), dict) else {}
        video_row = shot.get("video", {}) if isinstance(shot.get("video"), dict) else {}
        expected_asset_type = {"image": "storyboard", "video": "video_clip", "audio": "voice"}[
            role
        ]
        audio_line_id: int | None = None
        audio_cue_id = ""
        audio_kind = ""
        if role == "image":
            prompt = str(image_row.get("prompt") or shot.get("image_prompt") or "").strip()
            reference_assets = _split_asset_refs(str(image_row.get("reference_assets") or ""))
        elif role == "video":
            prompt = str(video_row.get("prompt") or shot.get("video_prompt") or "").strip()
            reference_assets = [source_image]
        elif audio_selection:
            audio_kind = str(audio_selection.get("asset_type") or "").strip().lower()
            sound_plan = planning_payload(path)
            if audio_kind == "voice":
                try:
                    audio_line_id = int(audio_selection.get("line_id"))
                except (TypeError, ValueError) as exc:
                    raise ValueError("Voice audio handoff requires an integer line_id.") from exc
                line = next(
                    (
                        item
                        for item in sound_plan["voice_lines"]
                        if str(item.get("line_id") or "") == str(audio_line_id)
                    ),
                    None,
                )
                if line is None:
                    raise ValueError(f"Unknown voice line: {audio_line_id}")
                if int(line.get("shot_number") or 0) != shot_number:
                    raise ValueError("Voice line does not belong to the requested shot.")
                expected_asset_type = "voice"
                prompt = "\n".join(
                    (
                        f"Speaker: {str(line.get('speaker') or '').strip()}",
                        f"Text: {str(line.get('text') or '').strip()}",
                        f"Voice direction: {str(line.get('voice_style') or '').strip()}",
                    )
                ).strip()
            else:
                audio_cue_id = str(audio_selection.get("cue_id") or "").strip()
                if not audio_cue_id:
                    raise ValueError("Sound-cue audio handoff requires cue_id.")
                cue = next(
                    (
                        item
                        for item in sound_plan["sound_cues"]
                        if str(item.get("cue_id") or "") == audio_cue_id
                    ),
                    None,
                )
                if cue is None:
                    raise ValueError(f"Unknown sound cue: {audio_cue_id}")
                if int(cue.get("shot_number") or 0) != shot_number:
                    raise ValueError("Sound cue does not belong to the requested shot.")
                cue_type = str(cue.get("cue_type") or "").strip().lower()
                expected_asset_type = "music" if cue_type == "music" else "sfx"
                if audio_kind and audio_kind != expected_asset_type:
                    raise ValueError(
                        f"Sound cue {audio_cue_id} expects {expected_asset_type}, not {audio_kind}."
                    )
                audio_kind = expected_asset_type
                prompt = "\n".join(
                    (
                        f"Cue type: {cue_type or expected_asset_type}",
                        f"Description: {str(cue.get('description') or '').strip()}",
                        f"Timing: {str(cue.get('timing') or '').strip()}",
                    )
                ).strip()
            reference_assets = []
        else:
            prompt = "\n".join(
                value
                for value in (
                    str(shot.get("dialogue") or "").strip(),
                    str(shot.get("narration") or "").strip(),
                    str(shot.get("music") or "").strip(),
                    str(shot.get("sound_effects") or "").strip(),
                )
                if value
            )
            reference_assets = []
        if not prompt:
            raise ValueError(f"Shot {shot_number} has no {role} prompt/content to hand off.")

        prompt_snapshot: dict[str, Any] = {
            "base_prompt": prompt,
            "positive_anchors": [],
            "negative_anchors": [],
            "canonical_image_negative_prompt": "",
            "effective_prompt": prompt,
        }
        reference_snapshot: dict[str, Any] = {
            "references": [],
            "candidate_ids": [],
            "locked_candidate_ids": [],
            "positive_anchors": [],
            "negative_anchors": [],
        }
        if role in {"image", "video"}:
            reference_snapshot = media_operator_reference_snapshot(
                path,
                shot_number,
                role=role,
                require_video_source=True,
            )
            canonical_negative = (
                str(image_row.get("negative_prompt") or "").strip()
                if role == "image"
                else ""
            )
            negative_anchors = list(reference_snapshot["negative_anchors"])
            if canonical_negative:
                negative_anchors.append(
                    {
                        "scope": "shot",
                        "entity_id": str(shot_number),
                        "prompt": canonical_negative,
                        "source": "image_prompts.csv.negative_prompt",
                    }
                )
            prompt_snapshot = {
                "base_prompt": prompt,
                "positive_anchors": list(reference_snapshot["positive_anchors"]),
                "negative_anchors": negative_anchors,
                "canonical_image_negative_prompt": canonical_negative,
            }
            prompt_snapshot["effective_prompt"] = _effective_media_prompt(
                prompt_snapshot
            )
            prompt = str(prompt_snapshot["effective_prompt"])
        candidate_count = int(
            configuration.get("candidate_count") or (2 if role == "image" else 1)
        )
        if not 1 <= candidate_count <= 20:
            raise ValueError("candidate_count must be between 1 and 20.")
        input_payload = {
            "role": role,
            "shot_number": shot_number,
            "prompt": prompt,
            "reference_assets": reference_assets,
            "source_image": source_image,
            "candidate_count": candidate_count,
            "target_provider": str(configuration.get("provider") or ""),
            "target_site": str(configuration.get("site") or configuration.get("provider") or ""),
            "target_model": str(configuration.get("model") or ""),
            "target_url": str(configuration.get("url") or ""),
            "expected_formats": list(configuration.get("expected_formats") or []),
            "operator_notes": str(configuration.get("operator_notes") or ""),
            "paid": bool(configuration.get("paid")),
            "terms_reviewed": bool(configuration.get("terms_reviewed")),
            "terms_reviewed_utc": str(configuration.get("terms_reviewed_utc") or ""),
            "pricing_reviewed": bool(configuration.get("pricing_reviewed")),
            "pricing_reviewed_utc": str(configuration.get("pricing_reviewed_utc") or ""),
            "terms_url": str(configuration.get("terms_url") or ""),
            "pricing_url": str(configuration.get("pricing_url") or ""),
            "destination_rights_confirmed": bool(destination_rights_confirmed),
            "project_revision": project_revision(path),
            "expected_asset_type": expected_asset_type,
        }
        if role in {"image", "video"}:
            confirmation = dict(rights_confirmation or {})
            references = list(reference_snapshot["references"])
            rights_bound = bool(
                destination_rights_confirmed
                and confirmation_covers_references(confirmation, references)
            )
            input_payload["destination_rights_confirmed"] = rights_bound
            input_payload["rights_confirmation"] = confirmation if rights_bound else {}
            input_payload["reference_snapshot"] = references
            input_payload["locked_references"] = [
                item
                for item in references
                if any(
                    scope in {"style", "character", "location", "scene", "prop"}
                    for scope in item.get("scopes", [])
                )
            ]
            input_payload["locked_reference_candidate_ids"] = reference_snapshot[
                "locked_candidate_ids"
            ]
            input_payload["prompt_snapshot"] = prompt_snapshot
        if role == "video":
            input_payload["source_image_candidate_id"] = str(
                selected_images[0].get("candidate_id") or ""
            )
        if role == "audio":
            input_payload["audio_kind"] = audio_kind or expected_asset_type
            input_payload["line_id"] = audio_line_id
            input_payload["cue_id"] = audio_cue_id
        input_hash = hashlib.sha256(
            json.dumps(input_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        model = str(configuration.get("model") or "")
        target_provider = str(configuration.get("provider") or "unselected")
        idempotency_key = make_idempotency_key(
            project_slug=path.name,
            stage=role,
            shot_number=shot_number,
            input_hash=input_hash,
            provider=f"{mode}:{target_provider}",
            model=model,
        )

    return JobStore(root).create_job(
        project_slug=path.name,
        kind=f"asset:{role}",
        provider=mode,
        input=input_payload,
        idempotency_key=idempotency_key,
        estimated_cost=str(configuration.get("cost_note") or "Operator must verify before submit."),
        estimated_cost_amount=(
            float(configuration["estimated_cost_amount"])
            if configuration.get("estimated_cost_amount") not in (None, "")
            else None
        ),
        cost_currency=str(configuration.get("currency") or ""),
        stage=role,
        shot_number=shot_number,
        input_hash=input_hash,
        model=model,
        settings=settings,
        candidate_limit=candidate_count,
    )


def reconcile_media_operator_job(root: Path, job_id: str) -> Job:
    """Complete a waiting handoff once its expected linked originals are imported."""

    store = JobStore(root)
    job = store.get_job(job_id)
    if not job.kind.startswith("asset:"):
        raise ValueError("Linked job is not a media operator task.")
    role = job.kind.split(":", 1)[1]
    expected_type = str(
        job.input.get("expected_asset_type")
        or {"image": "storyboard", "video": "video_clip", "audio": "voice"}[role]
    )
    expected_line = job.input.get("line_id")
    expected_cue = str(job.input.get("cue_id") or "")
    path = project_dir(root, job.project_slug)
    linked = [
        candidate
        for candidate in list_asset_candidates(path)
        if candidate.get("asset_type") == expected_type
        and isinstance(candidate.get("provenance"), dict)
        and candidate["provenance"].get("job_id") == job.id
        and (
            expected_line in (None, "")
            or str(candidate.get("line_id") or "") == str(expected_line)
        )
        and (
            not expected_cue
            or str(candidate.get("cue_id") or "") == expected_cue
        )
    ]
    required = max(1, int(job.input.get("candidate_count") or job.candidate_limit))
    if len(linked) < required or job.state == "succeeded":
        return job
    if job.state != "waiting_for_user":
        raise ValueError(f"Media task is not ready to collect imports (state: {job.state}).")
    candidate_ids = [str(candidate.get("candidate_id") or "") for candidate in linked]
    complete_media_handoff(path, job.id, role, candidate_ids=candidate_ids)
    return store.transition(
        job.id,
        "succeeded",
        event_type="media_operator_imports_collected",
        output={
            **job.output,
            "candidate_ids": candidate_ids,
            "imported_count": len(candidate_ids),
            "message": "Expected original media files imported; creative selection remains explicit.",
        },
    )


def enqueue_fixture_images(root: Path, slug: str) -> list[Job]:
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    store = JobStore(root)
    return [
        store.create_job(
            project_slug=path.name,
            kind="fixture_image",
            provider="demo_fixture",
            input={"shot_number": shot},
            idempotency_key=f"{path.name}:fixture-image:{shot}:v1",
        )
        for shot in FIXTURE_SHOTS
    ]


def enqueue_fixture_videos(root: Path, slug: str) -> list[Job]:
    path = project_dir(root, slug)
    selected = list_asset_candidates(path, status="selected")
    selected_shots = {
        int(item["shot_number"])
        for item in selected
        if item.get("asset_type") == "storyboard" and str(item.get("shot_number", "")).isdigit()
    }
    missing = set(FIXTURE_SHOTS) - selected_shots
    if missing:
        raise ValueError(
            "Select one image for every fixture shot first (missing shot(s): "
            + ", ".join(str(shot) for shot in sorted(missing))
            + ")."
        )
    store = JobStore(root)
    return [
        store.create_job(
            project_slug=path.name,
            kind="fixture_video",
            provider="demo_fixture",
            input={"shot_number": shot},
            idempotency_key=f"{path.name}:fixture-video:{shot}:v1",
        )
        for shot in FIXTURE_SHOTS
    ]


def enqueue_fixture_render(root: Path, slug: str) -> Job:
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    return JobStore(root).create_job(
        project_slug=path.name,
        kind="fixture_render",
        provider="demo_fixture",
        input={},
        idempotency_key=f"{path.name}:fixture-render:v1",
    )


def enqueue_rough_cut_render(
    root: Path,
    slug: str,
    *,
    expected_revision: str | None,
) -> Job:
    """Queue a deterministic local rough cut for the exact canonical edit."""

    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    input_payload = render_job_input(path, expected_revision=expected_revision)
    input_hash = hashlib.sha256(
        json.dumps(input_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return JobStore(root).create_job(
        project_slug=path.name,
        kind="rough_cut_render",
        provider="local_renderer",
        input=input_payload,
        idempotency_key=make_idempotency_key(
            project_slug=path.name,
            stage="edit_plan",
            shot_number=None,
            input_hash=input_hash,
            provider="local_renderer",
            model="deterministic-v1",
        ),
        stage="edit_plan",
        input_hash=input_hash,
        model="deterministic-v1",
        settings={"network": False, "paid": False},
    )


def enqueue_stage_job(
    root: Path,
    slug: str,
    stage: str,
    *,
    mode: str = "manual_file",
    input: dict[str, Any] | None = None,
) -> Job:
    if mode not in ("manual_file", "codex_web"):
        raise ValueError("Stage jobs support manual_file or codex_web mode.")
    get_stage_spec(stage)
    payload = input or {}
    path = project_dir(root, slug)
    defaults = stage_provider(stage, str(payload.get("provider_profile") or DEFAULT_PROVIDER_PROFILE))
    model = str(payload.get("target_model") or defaults.target_model or "operator")
    prompt = render_stage_prompt(root, path, stage)
    digest = hashlib.sha256(
        (prompt + "\n" + json.dumps(payload, ensure_ascii=False, sort_keys=True)).encode("utf-8")
    ).hexdigest()
    return JobStore(root).create_job(
        project_slug=path.name,
        kind=f"stage:{stage}",
        provider=mode,
        input=payload,
        idempotency_key=make_idempotency_key(
            project_slug=path.name,
            stage=stage,
            shot_number=None,
            input_hash=digest,
            provider=mode,
            model=model,
        ),
        stage=stage,
        input_hash=digest,
        model=model,
        settings={"mode": mode, "provider_profile": str(payload.get("provider_profile") or DEFAULT_PROVIDER_PROFILE)},
        max_concurrency=8,
    )


def estimate_external_batch(
    root: Path,
    slug: str,
    *,
    provider_id: str,
    stage: str,
    shot_numbers: list[int],
    candidate_count: int = 1,
) -> dict[str, Any]:
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    if stage not in EXTERNAL_MEDIA_STAGES:
        allowed = ", ".join(sorted(EXTERNAL_MEDIA_STAGES))
        raise ValueError(
            f"Unsupported external media stage {stage!r}; expected one of: {allowed}."
        )
    settings = ProviderRegistry(root).external(provider_id).settings
    normalized_shots = sorted(set(int(value) for value in shot_numbers))
    if not normalized_shots or any(value < 1 or value > 999 for value in normalized_shots):
        raise ValueError("shot_numbers must contain one or more values between 1 and 999.")
    canonical_shots = {
        int(value)
        for row in _read_csv(path / "shot_table.csv")
        if (value := str(row.get("shot_number") or "").strip()).isdigit()
    }
    if canonical_shots:
        unknown_shots = [
            shot_number
            for shot_number in normalized_shots
            if shot_number not in canonical_shots
        ]
        if unknown_shots:
            listed = ", ".join(str(value) for value in unknown_shots)
            raise ValueError(
                "shot_numbers must exist in canonical shot_table.csv; "
                f"unknown: {listed}."
            )
    elif settings.provider_id != "simulated_external":
        raise ValueError(
            "External provider jobs require at least one canonical shot in "
            "shot_table.csv."
        )
    if candidate_count < 1 or candidate_count > settings.candidate_limit:
        raise ValueError(
            f"candidate_count must be between 1 and {settings.candidate_limit} for {settings.provider_id}."
        )
    total_candidates = len(normalized_shots) * candidate_count
    return {
        "provider": settings.provider_id,
        "model": settings.model,
        "stage": stage,
        "shot_numbers": normalized_shots,
        "candidate_count": candidate_count,
        "jobs": len(normalized_shots),
        "total_candidates": total_candidates,
        "estimated_cost_amount": round(total_candidates * settings.unit_cost, 6),
        "currency": settings.currency,
        "requires_approval": settings.paid,
    }


def estimate_simulated_external_batch(
    root: Path,
    slug: str,
    *,
    stage: str,
    shot_numbers: list[int],
    candidate_count: int = 1,
) -> dict[str, Any]:
    return estimate_external_batch(
        root,
        slug,
        provider_id="simulated_external",
        stage=stage,
        shot_numbers=shot_numbers,
        candidate_count=candidate_count,
    )


def enqueue_external_batch(
    root: Path,
    slug: str,
    *,
    provider_id: str,
    stage: str,
    shot_numbers: list[int],
    candidate_count: int = 1,
    provider_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extra_input = provider_input or {}
    if not isinstance(extra_input, dict):
        raise ValueError("provider_input must be an object.")
    reserved = {"stage", "shot_number", "candidate_count"} & set(extra_input)
    if reserved:
        raise ValueError(
            "provider_input cannot replace reserved batch fields: "
            + ", ".join(sorted(reserved))
        )
    estimate = estimate_external_batch(
        root,
        slug,
        provider_id=provider_id,
        stage=stage,
        shot_numbers=shot_numbers,
        candidate_count=candidate_count,
    )
    settings = ProviderRegistry(root).external(provider_id).settings
    approval_token = secrets.token_urlsafe(32)
    store = JobStore(root)
    project_slug = project_dir(root, slug).name
    job_specs: list[dict[str, Any]] = []
    for shot_number in estimate["shot_numbers"]:
        payload = {
            "stage": stage,
            "shot_number": shot_number,
            "candidate_count": candidate_count,
            **extra_input,
        }
        input_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        job_specs.append(
            {
                "kind": f"external:{stage}",
                "input": payload,
                "idempotency_key": make_idempotency_key(
                    project_slug=project_slug,
                    stage=stage,
                    shot_number=shot_number,
                    input_hash=input_hash,
                    provider=settings.provider_id,
                    model=settings.model,
                ),
                "estimated_cost": (
                    f"{candidate_count * settings.unit_cost:.2f} {settings.currency}"
                ),
                "estimated_cost_amount": candidate_count * settings.unit_cost,
                "shot_number": shot_number,
                "input_hash": input_hash,
                "settings": settings.public_payload(),
                "max_concurrency": settings.max_concurrency,
                "candidate_limit": settings.candidate_limit,
            }
        )

    approval_batch: ApprovalBatch | None = None
    jobs: list[Job]
    if settings.paid:
        approval_batch, jobs = store.create_paid_job_batch(
            project_slug=project_slug,
            provider=settings.provider_id,
            model=settings.model,
            stage=stage,
            currency=settings.currency,
            job_specs=job_specs,
            approval_token=approval_token,
        )
        if approval_batch is None:
            approval_token = ""
    else:
        approval_token = ""
        jobs = [
            store.create_job(
                project_slug=project_slug,
                kind=str(spec["kind"]),
                provider=settings.provider_id,
                input=spec["input"],
                idempotency_key=str(spec["idempotency_key"]),
                requires_approval=False,
                estimated_cost=str(spec["estimated_cost"]),
                estimated_cost_amount=float(spec["estimated_cost_amount"]),
                cost_currency=settings.currency,
                stage=stage,
                shot_number=int(spec["shot_number"]),
                input_hash=str(spec["input_hash"]),
                model=settings.model,
                settings=spec["settings"],
                max_concurrency=int(spec["max_concurrency"]),
                candidate_limit=int(spec["candidate_limit"]),
            )
            for spec in job_specs
        ]
    return {
        "jobs": jobs,
        "estimate": estimate,
        "approval_token": approval_token,
        "approvable_job_ids": list(approval_batch.job_ids) if approval_batch else [],
        "approval_batch_id": approval_batch.id if approval_batch else "",
        "approval_scope": approval_batch_scope(approval_batch) if approval_batch else None,
        "approval_batch": approval_batch_payload(approval_batch) if approval_batch else None,
    }


def enqueue_simulated_external_batch(
    root: Path,
    slug: str,
    *,
    stage: str,
    shot_numbers: list[int],
    candidate_count: int = 1,
    simulation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return enqueue_external_batch(
        root,
        slug,
        provider_id="simulated_external",
        stage=stage,
        shot_numbers=shot_numbers,
        candidate_count=candidate_count,
        provider_input={"simulation": simulation or {}},
    )


def estimate_openrouter_seedance_batch(
    root: Path,
    slug: str,
    *,
    shot_numbers: list[int],
) -> dict[str, Any]:
    """Estimate the fixed one-candidate, five-second Seedance profile."""

    return estimate_external_batch(
        root,
        slug,
        provider_id="openrouter_seedance",
        stage="video",
        shot_numbers=shot_numbers,
        candidate_count=1,
    )


def prepare_openrouter_seedance_batch(
    root: Path,
    slug: str,
    *,
    shot_numbers: list[int] | None = None,
) -> dict[str, Any]:
    """Build exact paid inputs from selected local assets and canonical prompts.

    This is a read-only preflight.  It validates every path/hash binding but
    neither creates jobs nor contacts OpenRouter.
    """

    from mythoframe.openrouter_seedance import (
        OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER,
        OPENROUTER_SEEDANCE_SUBMISSION_READY,
    )

    path = project_dir(root, slug)
    if not path.is_dir():
        raise FileNotFoundError(f"Project does not exist: {path}")

    prompt_rows: dict[int, dict[str, str]] = {}
    for row in _read_csv(path / "video_prompts.csv"):
        raw_number = str(row.get("shot_number") or "").strip()
        if not raw_number.isdigit():
            continue
        shot_number = int(raw_number)
        if shot_number in prompt_rows:
            raise ValueError(f"video_prompts.csv contains duplicate Shot {shot_number} rows.")
        prompt_rows[shot_number] = row
    if not prompt_rows:
        raise ValueError("video_prompts.csv must contain at least one shot prompt.")

    selected = list_asset_candidates(path, status="selected")
    storyboard_by_shot: dict[int, dict[str, object]] = {}
    references: list[dict[str, str]] = []
    reference_preview: list[dict[str, str]] = []
    for candidate in selected:
        asset_type = str(candidate.get("asset_type") or "")
        if asset_type == "storyboard":
            raw_shot = candidate.get("shot_number")
            try:
                candidate_shot = int(str(raw_shot))
            except ValueError:
                continue
            if candidate_shot in storyboard_by_shot:
                raise ValueError(
                    f"Shot {candidate_shot} has more than one selected storyboard candidate."
                )
            storyboard_by_shot[candidate_shot] = candidate
        elif asset_type == "reference":
            binding = _selected_image_binding(path, candidate, label="Selected reference")
            references.append(binding)
            reference_preview.append(
                {
                    **binding,
                    "candidate_id": str(candidate.get("candidate_id") or ""),
                    "entity": str(candidate.get("entity") or ""),
                }
            )
    if len(references) > 4:
        raise ValueError(
            "OpenRouter Seedance accepts at most four selected continuity references; "
            "deselect extras before creating a paid batch."
        )

    if shot_numbers is None or shot_numbers == []:
        requested = sorted(set(prompt_rows) & set(storyboard_by_shot))
    else:
        normalized_shots: set[int] = set()
        for value in shot_numbers:
            if isinstance(value, bool):
                raise ValueError("shot_numbers must contain integers, not booleans.")
            try:
                normalized_shots.add(int(value))
            except (TypeError, ValueError) as exc:
                raise ValueError("shot_numbers must contain only integers.") from exc
        requested = sorted(normalized_shots)
    if not requested or any(value < 1 or value > 999 for value in requested):
        raise ValueError("shot_numbers must identify one or more shots between 1 and 999.")

    project_slug = path.name
    provider = ProviderRegistry(root).external("openrouter_seedance")
    shot_inputs: dict[int, dict[str, Any]] = {}
    preview: list[dict[str, Any]] = []
    for shot_number in requested:
        candidate = storyboard_by_shot.get(shot_number)
        if candidate is None:
            raise ValueError(f"Shot {shot_number} has no selected storyboard candidate.")
        prompt_row = prompt_rows.get(shot_number)
        if prompt_row is None:
            raise ValueError(f"Shot {shot_number} has no canonical video_prompts.csv row.")
        creative_prompt = str(prompt_row.get("prompt") or "").strip()
        if not creative_prompt:
            raise ValueError(f"Shot {shot_number} has an empty video prompt.")
        first_frame = _selected_image_binding(
            path,
            candidate,
            label=f"Selected Shot {shot_number} storyboard",
        )
        declared_source = str(prompt_row.get("source_image") or "").strip().replace("\\", "/")
        if declared_source and declared_source != first_frame["path"]:
            raise ValueError(
                f"Shot {shot_number} video prompt points to {declared_source!r}, but the selected "
                f"storyboard is {first_frame['path']!r}. Update video_prompts.csv before paid approval."
            )
        exact_prompt = (
            "OUTPUT CONTRACT: Generate one continuous clip of exactly 5 seconds at 16:9 and "
            "1080p with native synchronized audio. Pace the described action across the full "
            "five seconds. This output contract supersedes any conflicting duration below.\n\n"
            + creative_prompt
        )
        payload: dict[str, Any] = {
            "stage": "video",
            "shot_number": shot_number,
            "candidate_count": 1,
            "project_slug": project_slug,
            "prompt": exact_prompt,
            "first_frame_path": first_frame["path"],
            "first_frame_sha256": first_frame["sha256"],
            "duration_seconds": 5,
            "resolution": "1080p",
            "aspect_ratio": "16:9",
            "generate_audio": True,
            "reference_images": references,
        }
        payload = provider.validate_input_binding(payload)
        shot_inputs[shot_number] = {
            "prompt": payload["prompt"],
            "first_frame_path": payload["first_frame_path"],
            "first_frame_sha256": payload["first_frame_sha256"],
            "reference_images": payload["reference_images"],
        }
        preview.append(
            {
                "shot_number": shot_number,
                "candidate_id": str(candidate.get("candidate_id") or ""),
                "first_frame_path": first_frame["path"],
                "first_frame_sha256": first_frame["sha256"],
                "prompt_sha256": hashlib.sha256(exact_prompt.encode("utf-8")).hexdigest(),
            }
        )

    estimate = estimate_openrouter_seedance_batch(root, slug, shot_numbers=requested)
    return {
        "estimate": estimate,
        "shot_inputs": shot_inputs,
        "shots": preview,
        "references": reference_preview,
        "submission_occurred": False,
        "submission_ready": OPENROUTER_SEEDANCE_SUBMISSION_READY,
        "submission_blocker": (
            "" if OPENROUTER_SEEDANCE_SUBMISSION_READY else OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER
        ),
        "requires_explicit_paid_approval": True,
    }


def _selected_image_binding(
    project_path: Path,
    candidate: dict[str, object],
    *,
    label: str,
) -> dict[str, str]:
    relative = str(candidate.get("path") or "").strip().replace("\\", "/")
    if not relative:
        raise ValueError(f"{label} has no project-relative path.")
    source = (project_path / relative).resolve()
    try:
        source.relative_to(project_path.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} path escapes the project directory.") from exc
    if not source.is_file():
        raise FileNotFoundError(f"{label} file does not exist: {relative}")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    media = candidate.get("media")
    manifest_digest = str(media.get("sha256") or "") if isinstance(media, dict) else ""
    if manifest_digest and manifest_digest != digest:
        raise ValueError(
            f"{label} file hash no longer matches asset_manifest.json; re-import or repair it first."
        )
    return {"path": relative, "sha256": digest}


def enqueue_openrouter_seedance_batch(
    root: Path,
    slug: str,
    *,
    shot_inputs: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Create a paid approval batch bound to each shot's exact prompt and images.

    This function only writes durable awaiting-approval jobs.  It performs no
    provider request and cannot spend credits.
    """

    from mythoframe.openrouter_seedance import (
        OPENROUTER_SEEDANCE_ASPECT_RATIO,
        OPENROUTER_SEEDANCE_DURATION_SECONDS,
        OPENROUTER_SEEDANCE_RESOLUTION,
        OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER,
        OPENROUTER_SEEDANCE_SUBMISSION_READY,
    )

    if not OPENROUTER_SEEDANCE_SUBMISSION_READY:
        raise ValueError(OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER)

    if not isinstance(shot_inputs, dict) or not shot_inputs:
        raise ValueError("shot_inputs must be a non-empty object keyed by shot number.")
    normalized: dict[int, dict[str, Any]] = {}
    for raw_shot_number, raw_input in shot_inputs.items():
        if isinstance(raw_shot_number, bool):
            raise ValueError("shot_inputs keys must be integer shot numbers.")
        try:
            shot_number = int(raw_shot_number)
        except (TypeError, ValueError) as exc:
            raise ValueError("shot_inputs keys must be integer shot numbers.") from exc
        if shot_number in normalized:
            raise ValueError(f"Duplicate normalized shot input: {shot_number}.")
        if not isinstance(raw_input, dict):
            raise ValueError(f"shot_inputs[{shot_number}] must be an object.")
        allowed = {"prompt", "first_frame_path", "first_frame_sha256", "reference_images"}
        unknown = set(raw_input) - allowed
        if unknown:
            raise ValueError(
                f"Unknown shot_inputs[{shot_number}] fields: " + ", ".join(sorted(unknown))
            )
        normalized[shot_number] = dict(raw_input)

    estimate = estimate_openrouter_seedance_batch(
        root,
        slug,
        shot_numbers=list(normalized),
    )
    provider = ProviderRegistry(root).external("openrouter_seedance")
    settings = provider.settings
    project_slug = project_dir(root, slug).name
    job_specs: list[dict[str, Any]] = []
    for shot_number in estimate["shot_numbers"]:
        supplied = normalized[shot_number]
        payload: dict[str, Any] = {
            "stage": "video",
            "shot_number": shot_number,
            "candidate_count": 1,
            "project_slug": project_slug,
            "prompt": supplied.get("prompt"),
            "first_frame_path": supplied.get("first_frame_path"),
            "first_frame_sha256": supplied.get("first_frame_sha256"),
            "duration_seconds": OPENROUTER_SEEDANCE_DURATION_SECONDS,
            "resolution": OPENROUTER_SEEDANCE_RESOLUTION,
            "aspect_ratio": OPENROUTER_SEEDANCE_ASPECT_RATIO,
            "generate_audio": True,
            "reference_images": supplied.get("reference_images", []),
        }
        # Fail before approval creation if any local path/hash binding is stale.
        payload = provider.validate_input_binding(payload)
        input_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        job_specs.append(
            {
                "kind": "external:video",
                "input": payload,
                "idempotency_key": make_idempotency_key(
                    project_slug=project_slug,
                    stage="video",
                    shot_number=shot_number,
                    input_hash=input_hash,
                    provider=settings.provider_id,
                    model=settings.model,
                ),
                "estimated_cost": f"{settings.unit_cost:.3f} {settings.currency}",
                "estimated_cost_amount": settings.unit_cost,
                "shot_number": shot_number,
                "input_hash": input_hash,
                "settings": settings.public_payload(),
                "max_concurrency": settings.max_concurrency,
                "candidate_limit": settings.candidate_limit,
            }
        )

    approval_token = secrets.token_urlsafe(32)
    approval_batch, jobs = JobStore(root).create_paid_job_batch(
        project_slug=project_slug,
        provider=settings.provider_id,
        model=settings.model,
        stage="video",
        currency=settings.currency,
        job_specs=job_specs,
        approval_token=approval_token,
    )
    if approval_batch is None:
        approval_token = ""
    return {
        "jobs": jobs,
        "estimate": estimate,
        "approval_token": approval_token,
        "approvable_job_ids": list(approval_batch.job_ids) if approval_batch else [],
        "approval_batch_id": approval_batch.id if approval_batch else "",
        "approval_scope": approval_batch_scope(approval_batch) if approval_batch else None,
        "approval_batch": approval_batch_payload(approval_batch) if approval_batch else None,
    }


def approve_project_paid_batch(
    root: Path,
    slug: str,
    batch_id: str,
    *,
    approval_token: str,
    scope: dict[str, Any],
) -> dict[str, Any]:
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    batch, jobs = JobStore(root).approve_batch(
        batch_id,
        project_slug=path.name,
        approval_token=approval_token,
        scope=scope,
    )
    return {
        "approval_batch": approval_batch_payload(batch),
        "approved_job_ids": [job.id for job in jobs],
        "jobs": [job_payload(job) for job in jobs],
    }


def cancel_project_paid_batch(
    root: Path,
    slug: str,
    batch_id: str,
) -> dict[str, Any]:
    """Close an unconsumed paid scope and cancel all of its jobs atomically."""

    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    batch, jobs = JobStore(root).cancel_approval_batch(
        batch_id,
        project_slug=path.name,
    )
    return {
        "approval_batch": approval_batch_payload(batch),
        "cancelled_job_ids": [job.id for job in jobs],
        "jobs": [job_payload(job) for job in jobs],
        "fresh_retry_required": True,
        "next_step": (
            "Change the retry reason or generation inputs to create fresh durable jobs, "
            "then review and approve their new exact batch."
        ),
    }


def update_candidate_status(
    root: Path,
    slug: str,
    candidate_id: str,
    *,
    status: str,
    expected_revision: str | None,
    drift_labels: list[str] | tuple[str, ...] = (),
    retry_reason: str = "",
    notes: str = "",
    reviewed: bool = False,
    motion_reviewed: bool = False,
    motion_issues: list[str] | tuple[str, ...] = (),
    motion_notes: str = "",
) -> dict[str, Any]:
    path = project_dir(root, slug)
    with project_lock(path):
        assert_project_revision(path, expected_revision)
        candidate = next(
            (
                item
                for item in list_asset_candidates(path)
                if item.get("candidate_id") == candidate_id
            ),
            None,
        )
        if candidate is None:
            raise ValueError(f"Unknown asset candidate: {candidate_id}")
        if candidate.get("asset_type") != "reference" and str(candidate.get("shot_number", "")).isdigit():
            return record_candidate_review(
                path,
                candidate_id,
                status=status or None,
                drift_labels=drift_labels,
                retry_reason=retry_reason,
                notes=notes,
                reviewed=reviewed,
                motion_reviewed=motion_reviewed,
                motion_issues=motion_issues,
                motion_notes=motion_notes,
                expected_revision=None,
            )
        result = set_asset_status(path, candidate_id, status=status)
        return {
            "candidate_id": result.candidate_id,
            "status": result.status,
            "updated_files": [item.relative_to(path).as_posix() for item in result.updated_files],
            "revision": project_revision(path),
        }


def accept_candidate_native_audio(
    root: Path,
    slug: str,
    candidate_id: str,
    *,
    line_ids: list[int],
    cue_ids: list[str],
    watched_entire_clip: bool,
    accepted: bool,
    expected_revision: str | None,
    playback_proof: dict[str, Any],
    notes: str = "",
) -> dict[str, Any]:
    """Explicitly accept one selected real clip's native audio after playback.

    The manifest, edit plan, and every still-pending voice line for the shot are
    treated as one logical mutation.  All inputs are preflighted before the
    first write, and an exception restores the original bytes of every file
    whose replacement was attempted.
    """

    if watched_entire_clip is not True or accepted is not True:
        raise ValueError(
            "Native audio can be accepted only after explicitly watching and listening to the entire clip."
        )
    if not isinstance(line_ids, list) or any(
        isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in line_ids
    ):
        raise ValueError("line_ids must be a list of positive integers.")
    if len(set(line_ids)) != len(line_ids):
        raise ValueError("line_ids must not contain duplicates.")
    if not isinstance(cue_ids, list) or any(
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > 160
        or any(ord(character) < 32 for character in value)
        for value in cue_ids
    ):
        raise ValueError("cue_ids must be a list of non-empty cue identifiers up to 160 characters.")
    cue_ids = [value.strip() for value in cue_ids]
    if len(set(cue_ids)) != len(cue_ids):
        raise ValueError("cue_ids must not contain duplicates.")
    if not str(expected_revision or "").strip():
        raise ValueError("expected_revision is required. Refresh the project and retry.")
    notes = str(notes or "").strip()
    if len(notes) > 4000:
        raise ValueError("Native-audio acceptance notes must not exceed 4000 characters.")
    path = project_dir(root, slug)
    if not path.is_dir():
        raise FileNotFoundError(f"Project does not exist: {path}")
    with project_lock(path):
        assert_project_revision(path, expected_revision)
        manifest = load_asset_manifest(path)
        candidates = manifest.get("candidates", [])
        candidate = next(
            (
                item
                for item in candidates
                if isinstance(item, dict) and str(item.get("candidate_id") or "") == candidate_id
            ),
            None,
        )
        if candidate is None:
            raise ValueError(f"Unknown asset candidate: {candidate_id}")
        if candidate.get("asset_type") != "video_clip" or candidate.get("status") != "selected":
            raise ValueError("Native audio acceptance requires the selected video clip candidate.")
        media = candidate.get("media")
        if not isinstance(media, dict) or media.get("has_audio") is not True:
            raise ValueError("The selected video is not verified to contain an audio stream.")
        mime_type = str(media.get("mime_type") or "").strip().casefold()
        if not mime_type.startswith("video/"):
            raise ValueError("Native audio acceptance requires a media-inspected video clip.")
        source_text = " ".join(
            str(value or "").casefold()
            for value in (
                candidate.get("provider"),
                candidate.get("notes"),
                (candidate.get("provenance") or {}).get("provider_id")
                if isinstance(candidate.get("provenance"), dict)
                else "",
                (candidate.get("provenance") or {}).get("model")
                if isinstance(candidate.get("provenance"), dict)
                else "",
                (candidate.get("provenance") or {}).get("import_method")
                if isinstance(candidate.get("provenance"), dict)
                else "",
            )
        )
        if any(
            marker in source_text
            for marker in ("deterministic", "fixture", "local_renderer", "simulated", "simulation", "test-double")
        ):
            raise ValueError("Native audio acceptance requires a real provider or operator-imported video, not simulated media.")
        try:
            shot_number = int(candidate.get("shot_number"))
        except (TypeError, ValueError) as exc:
            raise ValueError("The selected video must belong to one shot.") from exc
        video_path = str(candidate.get("path") or "").strip().replace("\\", "/")
        if not video_path:
            raise ValueError("The selected video has no project-relative path.")
        video_file = (path / video_path).resolve()
        try:
            video_file.relative_to(path.resolve())
        except ValueError as exc:
            raise ValueError("The selected video path escapes the project.") from exc
        if Path(video_path).is_absolute() or not video_file.is_file():
            raise ValueError("The selected video file is missing from the project.")
        expected_sha256 = str(media.get("sha256") or "").strip().casefold()
        if len(expected_sha256) != 64 or any(character not in "0123456789abcdef" for character in expected_sha256):
            raise ValueError("The selected video has no valid manifest SHA-256 identity.")
        actual_sha256 = hashlib.sha256(video_file.read_bytes()).hexdigest()
        if actual_sha256 != expected_sha256:
            raise ValueError(
                "The selected video bytes no longer match asset_manifest.json; re-import the clip before accepting native audio."
            )
        media_duration = media.get("duration_seconds")
        if isinstance(media_duration, bool):
            raise ValueError("The selected video has no valid inspected duration for full-playback review.")
        try:
            inspected_duration = float(media_duration)
        except (TypeError, ValueError) as exc:
            raise ValueError("The selected video has no valid inspected duration for full-playback review.") from exc
        if not math.isfinite(inspected_duration) or inspected_duration <= 0:
            raise ValueError("The selected video has no valid inspected duration for full-playback review.")
        _validate_native_audio_playback_proof(
            playback_proof,
            candidate_id=candidate_id,
            video_path=video_path,
            video_sha256=expected_sha256,
            project_revision=str(expected_revision),
            inspected_duration=inspected_duration,
        )

        edit_path = path / "edit_plan.json"
        try:
            edit_plan = json.loads(edit_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("edit_plan.json must be a readable JSON object.") from exc
        if not isinstance(edit_plan, dict) or not isinstance(edit_plan.get("clips"), list):
            raise ValueError("edit_plan.json must contain a clips array.")
        shot_clips = [
            clip
            for clip in edit_plan["clips"]
            if isinstance(clip, dict) and str(clip.get("shot_number") or "") == str(shot_number)
        ]
        if len(shot_clips) != 1:
            raise ValueError("Native audio acceptance requires exactly one edit-plan clip for the selected shot.")
        edit_clip = shot_clips[0]
        edit_video_path = str(edit_clip.get("video_asset") or "").strip().replace("\\", "/")
        if edit_video_path != video_path:
            raise ValueError("The selected video is not the exact clip currently linked in edit_plan.json.")

        voice_path = path / "voice_lines.csv"
        try:
            raw_text = voice_path.read_text(encoding="utf-8-sig")
        except (FileNotFoundError, OSError, UnicodeDecodeError) as exc:
            raise ValueError("voice_lines.csv must be readable before native audio acceptance.") from exc
        reader = csv.DictReader(StringIO(raw_text))
        fieldnames = list(reader.fieldnames or [])
        rows = [dict(row) for row in reader]
        if not fieldnames or "line_id" not in fieldnames or "shot_number" not in fieldnames:
            raise ValueError("voice_lines.csv is missing line_id or shot_number columns.")
        if "audio_asset" not in fieldnames:
            fieldnames.append("audio_asset")
        if "status" not in fieldnames:
            fieldnames.append("status")
        pending_shot_lines: dict[int, dict[str, str]] = {}
        for row in rows:
            try:
                row_shot = int(str(row.get("shot_number") or ""))
                line_id = int(str(row.get("line_id") or ""))
            except ValueError:
                continue
            if row_shot == shot_number and str(row.get("status") or "").strip().casefold() == "pending":
                pending_shot_lines[line_id] = row
        if set(line_ids) != set(pending_shot_lines):
            raise ValueError(
                "line_ids must exactly match every pending voice_lines.csv line for this shot before native audio acceptance."
            )
        for line_id in line_ids:
            # Native dialogue/narration stays inside the selected MP4.  Keeping
            # audio_asset blank prevents the editor from mixing that same MP4
            # again as one external layer per line.
            pending_shot_lines[line_id]["audio_asset"] = ""
            pending_shot_lines[line_id]["status"] = "native_audio_accepted"

        buffer = StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        sound_path = path / "sound_plan.csv"
        try:
            sound_text = sound_path.read_text(encoding="utf-8-sig")
        except (FileNotFoundError, OSError, UnicodeDecodeError) as exc:
            raise ValueError("sound_plan.csv must be readable before native audio acceptance.") from exc
        sound_reader = csv.DictReader(StringIO(sound_text))
        sound_fieldnames = list(sound_reader.fieldnames or [])
        sound_rows = [dict(row) for row in sound_reader]
        if not sound_fieldnames or "cue_id" not in sound_fieldnames or "shot_number" not in sound_fieldnames:
            raise ValueError("sound_plan.csv is missing cue_id or shot_number columns.")
        if "audio_asset" not in sound_fieldnames:
            sound_fieldnames.append("audio_asset")
        if "status" not in sound_fieldnames:
            sound_fieldnames.append("status")
        pending_shot_cues: dict[str, dict[str, str]] = {}
        for row in sound_rows:
            try:
                row_shot = int(str(row.get("shot_number") or ""))
            except ValueError:
                continue
            if row_shot != shot_number:
                continue
            if str(row.get("status") or "").strip().casefold() not in {"", "pending"}:
                continue
            cue_id = str(row.get("cue_id") or "").strip()
            if cue_id:
                pending_shot_cues[cue_id] = row
        if set(cue_ids) != set(pending_shot_cues):
            raise ValueError(
                "cue_ids must exactly match every pending sound_plan.csv cue for this shot; optional cues must remain explicitly optional."
            )
        bindings = native_audio_bindings(
            rows,
            sound_rows,
            shot_number=shot_number,
            line_ids=line_ids,
            cue_ids=cue_ids,
        )
        plan_bindings = shot_audio_plan_bindings(
            rows,
            sound_rows,
            shot_number=shot_number,
        )
        for cue_id in cue_ids:
            pending_shot_cues[cue_id]["audio_asset"] = ""
            pending_shot_cues[cue_id]["status"] = "native_audio_accepted"
        sound_buffer = StringIO(newline="")
        sound_writer = csv.DictWriter(
            sound_buffer,
            fieldnames=sound_fieldnames,
            lineterminator="\n",
        )
        sound_writer.writeheader()
        sound_writer.writerows(sound_rows)
        edit_clip["include_native_audio"] = True
        edit_clip["sound_disposition"] = "native_audio_accepted"
        accepted_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        candidate["sound_disposition"] = "native_audio_accepted"
        candidate["native_audio_review"] = {
            "watched_entire_clip": True,
            "accepted": True,
            "accepted_utc": accepted_utc,
            "linked_line_ids": sorted(line_ids),
            "linked_cue_ids": sorted(cue_ids),
            "bindings": bindings,
            "shot_plan_bindings": plan_bindings,
            "playback_proof": {
                "proof_version": 1,
                "proof_kind": "localhost_html_media_ended_event",
                "candidate_id": candidate_id,
                "path": video_path,
                "sha256": expected_sha256,
                "project_revision": str(expected_revision),
                "duration_seconds": round(float(playback_proof["duration_seconds"]), 6),
                "playback_seconds": round(float(playback_proof["playback_seconds"]), 6),
                "playback_rate": 1.0,
                "muted": False,
                "volume": round(float(playback_proof["volume"]), 6),
                "ended": True,
                "seeking_detected": False,
                "completed_utc": str(playback_proof.get("completed_utc") or "").strip(),
                "session_id": str(playback_proof.get("session_id") or "").strip(),
            },
            "notes": notes,
        }
        candidate["updated_utc"] = accepted_utc
        manifest["version"] = 2
        manifest_path = path / "asset_manifest.json"
        replacements = (
            (voice_path, buffer.getvalue()),
            (sound_path, sound_buffer.getvalue()),
            (edit_path, json.dumps(edit_plan, ensure_ascii=False, indent=2) + "\n"),
            (manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"),
        )
        original_bytes = {target: target.read_bytes() for target, _ in replacements}
        attempted: list[Path] = []
        try:
            for target, content in replacements:
                attempted.append(target)
                atomic_write_text(target, content)
        except BaseException as exc:
            rollback_errors: list[str] = []
            for target in reversed(attempted):
                try:
                    atomic_write_bytes(target, original_bytes[target])
                except Exception as rollback_exc:  # pragma: no cover - catastrophic storage failure
                    rollback_errors.append(f"{target.name}: {rollback_exc}")
            if rollback_errors:
                raise RuntimeError(
                    "Native-audio acceptance failed and rollback was incomplete: "
                    + "; ".join(rollback_errors)
                ) from exc
            raise
        return {
            "candidate_id": candidate_id,
            "shot_number": shot_number,
            "sound_disposition": "native_audio_accepted",
            "linked_line_ids": sorted(line_ids),
            "linked_cue_ids": sorted(cue_ids),
            "accepted_utc": accepted_utc,
            "updated_files": [
                "voice_lines.csv",
                "sound_plan.csv",
                "edit_plan.json",
                "asset_manifest.json",
            ],
            "revision": project_revision(path),
        }


def _validate_native_audio_playback_proof(
    proof: dict[str, Any],
    *,
    candidate_id: str,
    video_path: str,
    video_sha256: str,
    project_revision: str,
    inspected_duration: float,
) -> None:
    """Validate browser playback evidence against the exact selected media identity.

    A localhost client can ultimately be modified by its operator, so this is an
    integrity and stale-state guard rather than a DRM attestation.  The HTTP
    layer additionally binds a short-lived server session to elapsed wall time.
    """

    if not isinstance(proof, dict):
        raise ValueError("playback_proof is required after full, non-seeking browser playback.")
    exact_values = {
        "candidate_id": candidate_id,
        "path": video_path,
        "sha256": video_sha256,
        "project_revision": project_revision,
    }
    for field, expected in exact_values.items():
        supplied = str(proof.get(field) or "").strip()
        if field == "path":
            supplied = supplied.replace("\\", "/")
        if field == "sha256":
            supplied = supplied.casefold()
        if supplied != expected:
            raise ValueError(f"Playback proof {field} does not match the exact selected clip snapshot.")
    if proof.get("proof_version") != 1:
        raise ValueError("Playback proof version is missing or unsupported.")
    if proof.get("ended") is not True or proof.get("seeking_detected") is not False:
        raise ValueError("Playback proof must come from a non-seeking playback that reached the media ended event.")
    try:
        duration = float(proof.get("duration_seconds"))
        playback_seconds = float(proof.get("playback_seconds"))
        playback_rate = float(proof.get("playback_rate"))
        volume = float(proof.get("volume"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Playback proof timing fields must be finite numbers.") from exc
    if not all(math.isfinite(value) for value in (duration, playback_seconds, playback_rate, volume)):
        raise ValueError("Playback proof timing fields must be finite numbers.")
    duration_tolerance = max(0.35, inspected_duration * 0.03)
    if abs(duration - inspected_duration) > duration_tolerance:
        raise ValueError("Playback proof duration does not match the inspected selected clip duration.")
    if abs(playback_rate - 1.0) > 0.001:
        raise ValueError("Native-audio review must be completed at normal 1x playback speed.")
    if proof.get("muted") is not False or volume <= 0 or volume > 1:
        raise ValueError("Native-audio review must be completed with audible, unmuted playback.")
    required_playback = max(0.1, inspected_duration - max(0.5, inspected_duration * 0.08))
    if playback_seconds < required_playback or playback_seconds > inspected_duration + 1.0:
        raise ValueError("Playback proof does not cover the full inspected clip duration.")
    completed_utc = str(proof.get("completed_utc") or "").strip()
    session_id = str(proof.get("session_id") or "").strip()
    if not completed_utc or len(completed_utc) > 64:
        raise ValueError("Playback proof must include its completion timestamp.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,160}", session_id):
        raise ValueError("Playback proof must include a valid localhost review session identifier.")


def bulk_retry_project_jobs(
    root: Path,
    slug: str,
    job_ids: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Retry only explicitly selected, local-safe jobs for one project.

    The complete request and project ownership are checked before any job is
    changed. Approval-sensitive, paid, submitted, or otherwise non-retryable
    jobs are reported as skipped; this operation never approves a job or
    creates a replacement paid submission.
    """

    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")
    if not isinstance(job_ids, (list, tuple)):
        raise ValueError("job_ids must be a list of explicit job IDs.")
    if not job_ids:
        raise ValueError("job_ids must contain at least one explicit job ID.")
    if len(job_ids) > 100:
        raise ValueError("job_ids cannot contain more than 100 entries.")

    normalized: list[str] = []
    for raw_job_id in job_ids:
        if not isinstance(raw_job_id, str) or not raw_job_id.strip():
            raise ValueError("Every job_ids entry must be a non-empty string.")
        job_id = raw_job_id.strip()
        if len(job_id) > 128:
            raise ValueError("Job IDs cannot exceed 128 characters.")
        normalized.append(job_id)
    if len(set(normalized)) != len(normalized):
        raise ValueError("job_ids must not contain duplicates.")

    store = JobStore(root)
    # Finish lookup and ownership validation before retrying anything, so a
    # typo or cross-project ID can never produce a partial batch mutation.
    jobs = [store.get_job(job_id) for job_id in normalized]
    foreign = [job.id for job in jobs if job.project_slug != path.name]
    if foreign:
        raise ValueError(
            "Every requested job must belong to project "
            f"{path.name}; foreign job ID(s): {', '.join(foreign)}."
        )

    results: list[dict[str, Any]] = []
    retried_job_ids: list[str] = []
    skipped_job_ids: list[str] = []
    for job in jobs:
        blockers = _bulk_retry_blockers(job)
        if blockers:
            skipped_job_ids.append(job.id)
            results.append(
                {
                    "job_id": job.id,
                    "outcome": "skipped",
                    "reason_code": blockers[0][0],
                    "reason": blockers[0][1],
                    "blockers": [
                        {"code": code, "message": message}
                        for code, message in blockers
                    ],
                    "job": job_payload(job),
                }
            )
            continue
        try:
            retried = store.retry_job(job.id)
        except InvalidJobTransition as exc:
            # JobStore remains the final authority if another local request
            # changes the ledger between review and mutation.
            skipped_job_ids.append(job.id)
            results.append(
                {
                    "job_id": job.id,
                    "outcome": "skipped",
                    "reason_code": "job_store_rejected",
                    "reason": str(exc),
                    "blockers": [
                        {"code": "job_store_rejected", "message": str(exc)}
                    ],
                    "job": job_payload(store.get_job(job.id)),
                }
            )
            continue
        retried_job_ids.append(job.id)
        results.append(
            {
                "job_id": job.id,
                "outcome": "retried",
                "reason_code": "safe_unpaid_retry",
                "reason": "Queued by the existing JobStore retry policy.",
                "blockers": [],
                "job": job_payload(retried),
            }
        )

    return {
        "project_slug": path.name,
        "requested_job_ids": normalized,
        "retried_job_ids": retried_job_ids,
        "skipped_job_ids": skipped_job_ids,
        "retried_count": len(retried_job_ids),
        "skipped_count": len(skipped_job_ids),
        "results": results,
        "approval_granted": False,
        "paid_work_authorized": False,
    }


def _bulk_retry_blockers(job: Job) -> list[tuple[str, str]]:
    blockers: list[tuple[str, str]] = []
    if job.archived:
        blockers.append(
            ("archived_history", "Imported execution history is read-only.")
        )
    approval_sensitive = bool(
        job.requires_approval
        or job.approved_utc
        or job.approval_consumed_utc
        or job.approval_expires_at is not None
        or job.input.get("paid")
        or job.settings.get("paid")
    )
    if approval_sensitive:
        blockers.append(
            (
                "approval_sensitive",
                "Job is approval-sensitive and requires a separate explicit workflow.",
            )
        )
    if (
        (job.estimated_cost_amount is not None and job.estimated_cost_amount > 0)
        or (job.actual_cost_amount is not None and job.actual_cost_amount > 0)
    ):
        blockers.append(
            ("paid_work", "Job has a positive estimated or actual cost.")
        )

    if job.submission_uncertain:
        blockers.append(
            (
                "submission_uncertain",
                "Provider acceptance is uncertain; bulk retry cannot safely replay it.",
            )
        )
    if job.remote_id or job.submitted_utc:
        blockers.append(
            (
                "remote_submission_exists",
                "Job already has evidence of a remote submission.",
            )
        )
    if job.submission_started_utc:
        blockers.append(
            (
                "submission_started",
                "Provider submission previously started; reconciliation or fresh review is required.",
            )
        )
    if job.state not in {"failed", "cancelled", "interrupted"}:
        blockers.append(
            (
                "state_not_retryable",
                f"Job state {job.state} is not eligible for bulk retry.",
            )
        )
    return blockers


def job_payload(job: Job) -> dict[str, Any]:
    return asdict(job)


def approval_batch_payload(batch: ApprovalBatch) -> dict[str, Any]:
    if batch.consumed_utc:
        status = "approved"
    elif batch.approval_expires_at <= 0:
        status = "cancelled"
    elif batch.approval_expires_at < time.time():
        status = "expired"
    else:
        status = "pending"
    return {
        "batch_id": batch.id,
        "scope": approval_batch_scope(batch),
        "scope_hash": batch.scope_hash,
        "approval_expires_at": batch.approval_expires_at,
        "consumed_utc": batch.consumed_utc,
        "status": status,
        "created_utc": batch.created_utc,
        "updated_utc": batch.updated_utc,
    }


def event_payload(event: JobEvent) -> dict[str, Any]:
    return asdict(event)


def create_stage_request(
    root: Path,
    slug: str,
    stage: str,
    *,
    mode: str = "manual_file",
    provider_profile: str = DEFAULT_PROVIDER_PROFILE,
    source_file: Path | None = None,
    target_site: str = "",
    target_model: str = "",
    operator_notes: str = "",
    expected_revision: str | None = None,
    request_id: str | None = None,
) -> RequestRecord:
    if mode not in GENERATION_MODES:
        raise ValueError(f"Unknown generation mode: {mode}")

    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")

    with project_lock(path):
        assert_project_revision(path, expected_revision)
        spec = get_stage_spec(stage)
        defaults = stage_provider(stage, provider_profile)
        prompt = render_stage_prompt(root, path, stage, source_file=source_file)
        metadata = {
            "provider_profile": provider_profile,
            "target_model": target_model or defaults.target_model,
            "target_site": target_site or defaults.target_site,
            "operator_notes": operator_notes or defaults.operator_notes,
            "expected_artifacts": ", ".join(spec.output_artifacts),
            "expected_format": spec.expected_format,
            "stage_title": spec.title,
            "paste_target": "matching .response.md below <!-- MODEL_OUTPUT_BELOW -->",
            "review_required": "true",
            "cost_policy": (
                "manual_file/codex_web by default; api_command only when explicitly configured"
            ),
        }
        return create_request(
            path,
            stage,
            prompt,
            mode=mode,
            metadata=metadata,
            acceptance_checklist=list(spec.acceptance_checklist),
            request_id=request_id,
        )


def create_next_stage_request(
    root: Path,
    slug: str,
    *,
    mode: str = "manual_file",
    provider_profile: str = DEFAULT_PROVIDER_PROFILE,
    source_file: Path | None = None,
    target_site: str = "",
    target_model: str = "",
    operator_notes: str = "",
    expected_revision: str | None = None,
) -> RequestRecord | None:
    path = project_dir(root, slug)
    if not path.exists():
        raise FileNotFoundError(f"Project does not exist: {path}")

    with project_lock(path):
        assert_project_revision(path, expected_revision)
        upcoming = next_stage(path)
        if upcoming is None:
            return None
        return create_stage_request(
            root,
            slug,
            upcoming.stage,
            mode=mode,
            provider_profile=provider_profile,
            source_file=source_file,
            target_site=target_site,
            target_model=target_model,
            operator_notes=operator_notes,
            expected_revision=expected_revision,
        )


def request_payload(record: RequestRecord, ready: bool) -> dict[str, Any]:
    return {
        "request_id": record.request_id,
        "stage": record.stage,
        "mode": record.mode,
        "state": "ready" if ready else "waiting",
        "target_site": record.target_site,
        "target_model": record.target_model,
        "request_path": str(record.request_path),
        "response_path": str(record.response_path),
    }


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            {key: (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(file)
            if any((value or "").strip() for value in row.values())
        ]


def _shot_payloads(path: Path, assets: list[dict[str, object]]) -> list[dict[str, Any]]:
    images = {row.get("shot_number", ""): row for row in _read_csv(path / "image_prompts.csv")}
    videos = {row.get("shot_number", ""): row for row in _read_csv(path / "video_prompts.csv")}
    payloads: list[dict[str, Any]] = []
    for row in _read_csv(path / "shot_table.csv"):
        shot_number = row.get("shot_number", "")
        image = images.get(shot_number, {})
        video = videos.get(shot_number, {})
        candidates = [
            item for item in assets if str(item.get("shot_number", "")) == shot_number
        ]
        payloads.append(
            {
                **row,
                "shot_number": int(shot_number) if shot_number.isdigit() else shot_number,
                "image": image,
                "video": video,
                "candidates": candidates,
            }
        )
    return payloads


def _split_asset_refs(value: str) -> list[str]:
    normalized = value.replace(";", ",").replace("\n", ",")
    return [item.strip() for item in normalized.split(",") if item.strip()]


def media_operator_reference_snapshot(
    project_path: Path,
    shot_number: int,
    *,
    role: str,
    require_video_source: bool = True,
) -> dict[str, Any]:
    """Resolve the exact prompt/reference inputs an image or video handoff will use."""

    if role not in {"image", "video"}:
        raise ValueError("Reference snapshots support image or video roles.")

    manifest = load_asset_manifest(project_path)
    candidates = [
        item
        for item in manifest.get("candidates", [])
        if isinstance(item, dict)
    ]
    candidates_by_id = {
        str(item.get("candidate_id") or "").strip(): item
        for item in candidates
        if str(item.get("candidate_id") or "").strip()
    }
    candidates_by_path = {
        str(item.get("path") or "").strip().replace("\\", "/"): item
        for item in candidates
        if str(item.get("path") or "").strip()
    }
    records: dict[str, dict[str, Any]] = {}
    candidate_ids: list[str] = []
    positive_anchors: list[dict[str, str]] = []
    negative_anchors: list[dict[str, str]] = []

    def remember_candidate_id(value: object) -> str:
        candidate_id = str(value or "").strip()
        if candidate_id and candidate_id not in candidate_ids:
            candidate_ids.append(candidate_id)
        return candidate_id

    def add_path(
        value: object,
        *,
        candidate_id: object = "",
        scope: str,
        entity_id: object = "",
    ) -> None:
        relative = str(value or "").strip().replace("\\", "/")
        if not relative:
            return
        root = project_path.resolve()
        target = (project_path / relative).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Reference path escapes the project: {relative}") from exc
        manifest_candidate = candidates_by_path.get(relative)
        manifest_hash = _candidate_file_sha256(manifest_candidate)
        target_is_file = target.is_file()
        key = relative
        record = records.setdefault(
            key,
            {
                "path": relative,
                "sha256": (
                    manifest_hash
                    or (_file_sha256(target) if target_is_file else "")
                ),
                "bytes": target.stat().st_size if target_is_file else 0,
                "candidate_ids": [],
                "scopes": [],
                "entity_ids": [],
            },
        )
        safe_candidate_id = remember_candidate_id(candidate_id)
        safe_entity_id = str(entity_id or "").strip()
        if safe_candidate_id and safe_candidate_id not in record["candidate_ids"]:
            record["candidate_ids"].append(safe_candidate_id)
        if scope and scope not in record["scopes"]:
            record["scopes"].append(scope)
        if safe_entity_id and safe_entity_id not in record["entity_ids"]:
            record["entity_ids"].append(safe_entity_id)

    def add_candidate(
        value: object,
        *,
        scope: str,
        entity_id: object = "",
    ) -> None:
        candidate_id = remember_candidate_id(value)
        candidate = candidates_by_id.get(candidate_id)
        if not candidate or candidate.get("asset_type") != "reference":
            return
        add_path(
            candidate.get("path"),
            candidate_id=candidate_id,
            scope=scope,
            entity_id=entity_id,
        )

    def add_lock(
        lock: object,
        *,
        scope: str,
        entity_id: object = "",
    ) -> None:
        if not isinstance(lock, dict) or not lock.get("locked"):
            return
        positive_field = "identity_prompt" if scope == "character" else "positive_prompt"
        positive = str(lock.get(positive_field) or "").strip()
        negative = str(lock.get("negative_prompt") or "").strip()
        source = (
            f"character_lock[{entity_id}].{positive_field}"
            if scope == "character"
            else f"{scope}_lock.{positive_field}"
        )
        if positive:
            positive_anchors.append(
                {
                    "scope": scope,
                    "entity_id": str(entity_id or ""),
                    "prompt": positive,
                    "source": source,
                }
            )
        if negative:
            negative_anchors.append(
                {
                    "scope": scope,
                    "entity_id": str(entity_id or ""),
                    "prompt": negative,
                    "source": (
                        f"character_lock[{entity_id}].negative_prompt"
                        if scope == "character"
                        else f"{scope}_lock.negative_prompt"
                    ),
                }
            )
        for candidate_id in lock.get("reference_candidate_ids", []):
            add_candidate(candidate_id, scope=scope, entity_id=entity_id)
        for path in lock.get("reference_assets", []):
            relative = str(path or "").strip().replace("\\", "/")
            candidate = candidates_by_path.get(relative)
            resolved_id = (
                str(candidate.get("candidate_id") or "")
                if candidate and candidate.get("asset_type") == "reference"
                else ""
            )
            add_path(
                relative,
                candidate_id=resolved_id,
                scope=scope,
                entity_id=entity_id,
            )

    continuity = load_continuity_review(project_path)
    add_lock(continuity.get("style_lock"), scope="style")

    worlds = load_worlds(project_path)
    scenes = sorted(
        (
            scene
            for scene in worlds.get("scenes", [])
            if isinstance(scene, dict)
            and shot_number in scene.get("shot_numbers", [])
        ),
        key=lambda scene: str(scene.get("id") or ""),
    )
    shot_review = next(
        (
            review
            for review in continuity.get("shot_reviews", [])
            if isinstance(review, dict) and review.get("shot_number") == shot_number
        ),
        {},
    )
    character_ids = {
        str(value or "").strip()
        for value in shot_review.get("character_ids", [])
        if str(value or "").strip()
    }
    for scene in scenes:
        character_ids.update(
            str(value or "").strip()
            for value in scene.get("cast_character_ids", [])
            if str(value or "").strip()
        )
    character_locks = {
        str(lock.get("character_id") or ""): lock
        for lock in continuity.get("character_locks", [])
        if isinstance(lock, dict)
    }
    for character_id in sorted(character_ids):
        add_lock(
            character_locks.get(character_id),
            scope="character",
            entity_id=character_id,
        )

    locations_by_id = {
        str(card.get("id") or ""): card
        for card in worlds.get("locations", [])
        if isinstance(card, dict)
    }
    props_by_id = {
        str(card.get("id") or ""): card
        for card in worlds.get("props", [])
        if isinstance(card, dict)
    }

    def add_selected_world_references(
        card: object,
        *,
        scope: str,
    ) -> None:
        if not isinstance(card, dict):
            return
        entity_id = str(card.get("id") or "")
        for candidate_id in card.get("reference_candidate_ids", []):
            candidate = candidates_by_id.get(str(candidate_id or "").strip())
            if candidate and candidate.get("status") == "selected":
                add_candidate(candidate_id, scope=scope, entity_id=entity_id)

    location_ids = sorted(
        {
            str(scene.get("location_id") or "").strip()
            for scene in scenes
            if str(scene.get("location_id") or "").strip()
        }
    )
    prop_ids = sorted(
        {
            str(value or "").strip()
            for scene in scenes
            for value in scene.get("prop_ids", [])
            if str(value or "").strip()
        }
    )
    for location_id in location_ids:
        add_selected_world_references(
            locations_by_id.get(location_id),
            scope="location",
        )
    for scene in scenes:
        add_selected_world_references(scene, scope="scene")
    for prop_id in prop_ids:
        add_selected_world_references(
            props_by_id.get(prop_id),
            scope="prop",
        )

    locked_candidate_ids = list(candidate_ids)
    image_rows = [
        row
        for row in _read_csv(project_path / "image_prompts.csv")
        if str(row.get("shot_number") or "").strip() == str(shot_number)
    ]
    image_row = image_rows[-1] if image_rows else {}
    if role == "image":
        for reference_path in _split_asset_refs(
            str(image_row.get("reference_assets") or "")
        ):
            candidate = candidates_by_path.get(reference_path.replace("\\", "/"))
            add_path(
                reference_path,
                candidate_id=(
                    str(candidate.get("candidate_id") or "")
                    if isinstance(candidate, dict)
                    else ""
                ),
                scope="shot_reference",
                entity_id=(
                    str(candidate.get("entity") or "")
                    if isinstance(candidate, dict)
                    else ""
                ),
            )
    else:
        selected_sources = [
            candidate
            for candidate in candidates
            if candidate.get("asset_type") == "storyboard"
            and str(candidate.get("shot_number") or "") == str(shot_number)
            and candidate.get("status") == "selected"
        ]
        if len(selected_sources) != 1:
            if require_video_source:
                raise ValueError(
                    "Prepare video only after exactly one storyboard candidate is selected for this shot."
                )
        else:
            source = selected_sources[0]
            add_path(
                source.get("path"),
                candidate_id=source.get("candidate_id"),
                scope="source_image",
                entity_id=source.get("entity"),
            )

    return {
        "references": list(records.values()),
        "candidate_ids": candidate_ids,
        "locked_candidate_ids": locked_candidate_ids,
        "positive_anchors": positive_anchors,
        "negative_anchors": negative_anchors,
    }


def _effective_media_prompt(prompt_snapshot: dict[str, Any]) -> str:
    base = str(prompt_snapshot.get("base_prompt") or "").strip()
    positives = [
        str(item.get("prompt") or "").strip()
        for item in prompt_snapshot.get("positive_anchors", [])
        if isinstance(item, dict) and str(item.get("prompt") or "").strip()
    ]
    negatives = [
        str(item.get("prompt") or "").strip()
        for item in prompt_snapshot.get("negative_anchors", [])
        if isinstance(item, dict) and str(item.get("prompt") or "").strip()
    ]
    sections = [base]
    if positives:
        sections.append(
            "Continuity anchors (preserve exactly):\n- " + "\n- ".join(positives)
        )
    if negatives:
        sections.append(
            "Negative continuity constraints (avoid all):\n- "
            + "\n- ".join(negatives)
        )
    return "\n\n".join(section for section in sections if section)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _candidate_file_sha256(candidate: object) -> str:
    if not isinstance(candidate, dict):
        return ""
    media = candidate.get("media", {})
    media = media if isinstance(media, dict) else {}
    digest = str(
        media.get("sha256")
        or candidate.get("file_sha256")
        or candidate.get("sha256")
        or ""
    ).strip().lower()
    return (
        digest
        if len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)
        else ""
    )
