"""Manual video-provider workbench and guarded local inbox collection.

The provider website remains a human-operated boundary.  This module freezes
the exact image, prompt, settings, filename, provenance, and review order shown
to that operator, then safely collects a downloaded MP4 back into the normal
asset pipeline.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import mythoframe.media as media_tools
from mythoframe.editing import edit_workspace_payload
from mythoframe.media import import_asset, load_asset_manifest
from mythoframe.production import (
    load_production_profile,
    matching_exact_destination_rights_confirmation,
    record_destination_rights_confirmation,
)
from mythoframe.storage import atomic_copy_file
from mythoframe.uploads import validate_candidate_id
from mythoframe.sequence_qa import sequence_qa_payload
from mythoframe.release_readiness import source_rights_cleared as project_source_rights_cleared
from mythoframe.subtitles import subtitle_input_sha256


PLAN_FILE = "manual_generation_plan.json"
PLAN_VERSION = 1
MAX_MANUAL_ATTEMPTS = 10


def provider_workbench_payload(
    project_path: Path,
    *,
    source_rights_cleared: bool,
    provider_id: str = "",
) -> dict[str, Any]:
    """Return the complete manual-generate/import/review checklist."""

    source_rights_cleared = bool(
        source_rights_cleared and project_source_rights_cleared(project_path)
    )
    plan = _load_or_build_plan(project_path)
    selected_provider = _selected_provider(plan, provider_id)
    profile = load_production_profile(project_path)
    manifest = load_asset_manifest(project_path)
    candidates = list(manifest.get("candidates", []))
    continuity = _json_object(project_path / "continuity_review.json")
    edit_plan = _json_object(project_path / "edit_plan.json")
    generation_order = [int(value) for value in plan["generation_order"]]
    proof_shot = int(plan["proof_shot"])
    shot_specs = {int(item["shot_number"]): item for item in plan["shots"]}

    # Compute the proof state before applying its dependency to later shots.
    proof_complete = _shot_completion(
        project_path,
        proof_shot,
        candidates,
        continuity,
        plan=plan,
        spec=shot_specs[proof_shot],
        native_audio=bool(plan["shared_settings"].get("native_audio", True)),
    )["complete"]

    shots: list[dict[str, Any]] = []
    for order_index, shot_number in enumerate(generation_order, start=1):
        spec = shot_specs[shot_number]
        source_relative = str(spec["source_image"])
        source = _project_file(project_path, source_relative)
        expected_source_hash = str(spec.get("source_sha256") or "").lower()
        actual_source_hash = _file_sha256(source) if source.is_file() else ""
        source_hash_matches = bool(
            expected_source_hash
            and actual_source_hash
            and expected_source_hash == actual_source_hash
        )
        references = _shot_references(
            project_path,
            shot_number,
            source_relative,
            candidates,
            continuity,
        )
        references_valid = bool(references) and all(
            item.get("exists") is True and item.get("hash_matches") is True
            for item in references
        )
        rights_confirmation = (
            matching_exact_destination_rights_confirmation(
                profile,
                stage="video",
                shot_number=shot_number,
                provider=str(selected_provider["provider"]),
                model=str(plan["shared_settings"].get("model") or ""),
                site=str(selected_provider["site"]),
                destination_url=str(selected_provider["url"]),
                references=references,
            )
            if references_valid
            else None
        )
        completion = _shot_completion(
            project_path,
            shot_number,
            candidates,
            continuity,
            plan=plan,
            spec=spec,
            native_audio=bool(plan["shared_settings"].get("native_audio", True)),
        )
        max_attempts = int(spec.get("max_attempts") or 1)
        attempts = [
            _attempt_payload(
                project_path,
                plan,
                shot_number,
                attempt,
                candidates,
            )
            for attempt in range(1, max_attempts + 1)
        ]
        next_attempt = next(
            (item for item in attempts if not item["imported"]),
            None,
        )
        dependency_locked = shot_number != proof_shot and not proof_complete
        blockers: list[str] = []
        if not source_rights_cleared:
            blockers.append(
                "Record a truthful source/adaptation rights basis in Story before upload."
            )
        if not rights_confirmation:
            blockers.append(
                "Confirm the exact provider destination and every displayed reference hash for this shot."
            )
        if not references:
            blockers.append("No exact selected reference set is available for this shot.")
        elif not references_valid:
            blockers.append("One or more selected reference files are missing or changed after selection.")
        if dependency_locked:
            blockers.append(
                f"Shot {proof_shot} must pass picture, motion, and native-audio review first."
            )
        if not source.is_file():
            blockers.append("The selected source image is missing.")
        elif not source_hash_matches:
            blockers.append("The selected source image bytes changed after this plan was frozen.")
        imported_attempts = [item for item in attempts if item["imported"]]
        latest_imported = imported_attempts[-1] if imported_attempts else None
        retry_allowed = not imported_attempts or _attempt_explicitly_needs_retry(
            latest_imported,
            continuity,
            shot_number,
        )
        if imported_attempts and not retry_allowed and not completion["complete"]:
            blockers.append(
                "Review the imported take in Shots; explicitly reject it or record a retry reason before spending another attempt."
            )
        if next_attempt is None and not completion["complete"]:
            blockers.append("All frozen attempts are used; revise the plan explicitly before generating more.")
        can_generate = bool(
            not blockers
            and not completion["complete"]
            and retry_allowed
            and next_attempt is not None
        )
        for attempt_payload in attempts:
            attempt_payload["eligible_for_collection"] = bool(
                can_generate
                and next_attempt
                and attempt_payload["attempt"] == next_attempt["attempt"]
            )
        status = _operator_status(
            completion=completion,
            attempts=attempts,
            dependency_locked=dependency_locked,
            can_generate=can_generate,
        )
        shots.append(
            {
                "shot_number": shot_number,
                "order": order_index,
                "proof_shot": shot_number == proof_shot,
                "status": status,
                "complete": completion["complete"],
                "can_generate": can_generate,
                "dependency_locked": dependency_locked,
                "blockers": blockers,
                "source_image": source_relative,
                "source_absolute_path": str(source),
                "source_exists": source.is_file(),
                "source_sha256": expected_source_hash,
                "source_actual_sha256": actual_source_hash,
                "source_hash_matches": source_hash_matches,
                "references": references,
                "prompt_en": str(spec.get("prompt_en") or ""),
                "prompt_zh": str(spec.get("prompt_zh") or ""),
                "acceptance": [str(item) for item in spec.get("acceptance", [])],
                "max_attempts": max_attempts,
                "attempts": attempts,
                "next_attempt": next_attempt,
                "retry_allowed": retry_allowed,
                "selected_candidate": completion["selected_candidate"],
                "continuity_motion_reviewed": completion["continuity_motion_reviewed"],
                "native_audio_reviewed": completion["native_audio_reviewed"],
                "technical_eligible": completion["technical_eligible"],
                "technical_blockers": completion["technical_blockers"],
                "selected_media": completion["selected_media"],
                "destination_rights_confirmation_id": str(
                    (rights_confirmation or {}).get("confirmation_id") or ""
                ),
            }
        )

    all_shots_complete = bool(shots) and all(item["complete"] for item in shots)
    clip_paths = [
        str(item.get("video_asset") or "")
        for item in edit_plan.get("clips", [])
        if isinstance(item, Mapping)
    ]
    edit_uses_only_video = bool(clip_paths) and all(
        Path(value).suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}
        for value in clip_paths
    )
    edit_payload = edit_workspace_payload(project_path)
    draft_current = bool(
        edit_uses_only_video
        and not edit_payload.get("blockers")
        and _edit_selected_clips_current(project_path, edit_plan, candidates, plan=plan)
    )
    subtitles_current = _subtitle_exports_current(project_path)
    qa_payload = sequence_qa_payload(project_path)
    release = qa_payload.get("release_readiness", {})
    selected_export = release.get("selected_export", {}) if isinstance(release, Mapping) else {}
    export_current = bool(
        isinstance(selected_export, Mapping)
        and selected_export.get("bytes_match_manifest") is True
        and selected_export.get("path")
    )
    technical_qa_current = bool(qa_payload.get("objective_checks_passed"))
    human_review_current = bool(
        isinstance(release, Mapping)
        and release.get("human_quality_review_accepted") is True
        and release.get("accepted") is True
    )
    post_steps = [
        _step("real_clips", "Generate and approve every real clip", all_shots_complete),
        _step("draft_edit", "Build the current draft edit from selected clips", draft_current),
        _step("subtitles", "Export current hash-bound SRT and VTT subtitles", subtitles_current),
        _step("selected_export", "Render and select the exact hash-matching export", export_current),
        _step("technical_qa", "Pass hash-bound render, subtitle, timing, and mix QA", technical_qa_current),
        _step(
            "human_review",
            "Watch and accept picture, continuity, voice, sound, subtitles, and mix",
            human_review_current,
        ),
    ]
    return {
        "version": PLAN_VERSION,
        "title": str(plan.get("title") or "Manual video generation"),
        "provider_family": str(plan.get("provider_family") or "Video provider"),
        "providers": [_normalize_provider(plan, item) for item in plan.get("providers", [])],
        "selected_provider": selected_provider,
        "shared_settings": dict(plan["shared_settings"]),
        "postprocess": dict(plan.get("postprocess", {})),
        "proof_shot": proof_shot,
        "proof_complete": proof_complete,
        "generation_order": generation_order,
        "source_rights_cleared": bool(source_rights_cleared),
        "inbox": str(plan["inbox"]),
        "inbox_absolute_path": str(_project_file(project_path, str(plan["inbox"]))),
        "shots": shots,
        "all_shots_complete": all_shots_complete,
        "post_steps": post_steps,
        "next_action": _next_action(shots, post_steps, source_rights_cleared),
        "manual_only": True,
        "provider_contacted": False,
    }


def import_workbench_video(
    project_path: Path,
    *,
    shot_number: int,
    attempt: int,
    provider_id: str = "",
    original_filename: str = "",
) -> dict[str, Any]:
    """Import one exact, already-downloaded provider MP4 from the frozen inbox."""

    plan = _load_or_build_plan(project_path)
    selected_provider = _selected_provider(plan, provider_id)
    shot_specs = {int(item["shot_number"]): item for item in plan["shots"]}
    if shot_number not in shot_specs:
        raise ValueError(f"Shot {shot_number} is not in {PLAN_FILE}.")
    max_attempts = int(shot_specs[shot_number].get("max_attempts") or 1)
    if attempt < 1 or attempt > max_attempts:
        raise ValueError(f"Attempt must be between 1 and {max_attempts} for Shot {shot_number}.")

    filename = _format_template(plan["filename_template"], shot_number, attempt)
    candidate_id = _format_template(plan["candidate_id_template"], shot_number, attempt)
    source = _project_file(project_path, f"{plan['inbox']}/{filename}")
    if not source.is_file():
        raise FileNotFoundError(f"Downloaded provider file is missing: {source}")

    spec = shot_specs[shot_number]
    selected_source = _project_file(project_path, str(spec["source_image"]))
    expected_hash = str(spec.get("source_sha256") or "").lower()
    if not selected_source.is_file() or _file_sha256(selected_source) != expected_hash:
        raise ValueError("The frozen source image is missing or its SHA-256 changed; do not import against stale provenance.")
    manifest = load_asset_manifest(project_path)
    candidates = list(manifest.get("candidates", []))
    continuity = _json_object(project_path / "continuity_review.json")
    references = _shot_references(
        project_path,
        shot_number,
        str(spec["source_image"]),
        candidates,
        continuity,
    )
    if not references or not all(
        item.get("exists") is True and item.get("hash_matches") is True
        for item in references
    ):
        raise ValueError("The exact selected reference set is missing or changed; do not import stale provider output.")
    profile = load_production_profile(project_path)
    confirmation = matching_exact_destination_rights_confirmation(
        profile,
        stage="video",
        shot_number=shot_number,
        provider=str(selected_provider["provider"]),
        model=str(plan["shared_settings"].get("model") or ""),
        site=str(selected_provider["site"]),
        destination_url=str(selected_provider["url"]),
        references=references,
    )
    if confirmation is None:
        raise ValueError("Confirm the exact provider destination and current reference hashes before importing.")
    media_facts = _inspect_valid_video(
        source,
        require_audio=bool(plan["shared_settings"].get("native_audio", True)),
    )
    settings = _generation_settings(
        plan,
        spec,
        selected_provider,
        attempt=attempt,
        references=references,
        confirmation_id=str(confirmation.get("confirmation_id") or ""),
    )
    input_hash = _settings_sha256(settings)

    existing = next(
        (
            item
            for item in manifest.get("candidates", [])
            if item.get("candidate_id") == candidate_id
        ),
        None,
    )
    if existing is not None:
        if not _existing_import_matches(
            project_path,
            existing,
            shot_number=shot_number,
            attempt=attempt,
            provider=selected_provider,
            model=str(plan["shared_settings"].get("model") or ""),
            settings=settings,
            input_hash=input_hash,
            file_sha256=str(media_facts["sha256"]),
        ):
            raise ValueError(
                f"Candidate {candidate_id} already exists with different bytes or provenance; fix the plan collision or use the next attempt."
            )
        return {
            "candidate_id": candidate_id,
            "path": str(existing.get("path") or ""),
            "attempt": attempt,
            "already_imported": True,
        }

    _require_attempt_eligible(
        project_path,
        shot_number=shot_number,
        attempt=attempt,
        provider_id=provider_id,
    )

    before_video_files = _video_asset_files(project_path)
    try:
        result = import_asset(
            project_path,
            source,
            "video_clip",
            candidate_id=candidate_id,
            provider=str(selected_provider["provider"]),
            model=str(plan["shared_settings"].get("model") or ""),
            settings=settings,
            request_id=f"manual-workbench-shot-{shot_number:03d}-attempt-{attempt:03d}",
            attempt_number=attempt,
            input_hash=input_hash,
            import_method="manual_file",
            notes=(
                "Collected from the exact manual provider workbench inbox. "
                "Unreviewed: select explicitly, approve continuity/motion, then play the full clip at 1x before accepting native audio."
            ),
            shot=shot_number,
            label="rough_cut",
            version=None,
            source_label=f"provider-workbench-inbox:{filename}",
            original_filename=original_filename or filename,
            mime_type="video/mp4",
            sound_disposition="unreviewed",
        )
    except Exception:
        for created in _video_asset_files(project_path) - before_video_files:
            created.unlink(missing_ok=True)
        raise
    return {
        "candidate_id": result.candidate_id,
        "path": result.destination.relative_to(project_path).as_posix(),
        "attempt": attempt,
        "already_imported": False,
    }


def collect_workbench_upload(
    project_path: Path,
    source: Path,
    *,
    shot_number: int,
    attempt: int,
    provider_id: str,
    original_filename: str = "",
) -> dict[str, Any]:
    """Copy a browser-selected MP4 into the exact inbox name, then import it."""

    plan = _load_or_build_plan(project_path)
    _selected_provider(plan, provider_id)
    shot_specs = {int(item["shot_number"]): item for item in plan["shots"]}
    if shot_number not in shot_specs:
        raise ValueError(f"Shot {shot_number} is not in {PLAN_FILE}.")
    max_attempts = int(shot_specs[shot_number].get("max_attempts") or 1)
    if attempt < 1 or attempt > max_attempts:
        raise ValueError(f"Attempt must be between 1 and {max_attempts} for Shot {shot_number}.")
    filename = _format_template(plan["filename_template"], shot_number, attempt)
    candidate_id = _format_template(plan["candidate_id_template"], shot_number, attempt)
    already_manifested = any(
        item.get("candidate_id") == candidate_id
        for item in load_asset_manifest(project_path).get("candidates", [])
        if isinstance(item, Mapping)
    )
    if not already_manifested:
        _require_attempt_eligible(
            project_path,
            shot_number=shot_number,
            attempt=attempt,
            provider_id=provider_id,
        )
    destination = _project_file(project_path, f"{plan['inbox']}/{filename}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _inspect_valid_video(
        source,
        require_audio=bool(plan["shared_settings"].get("native_audio", True)),
    )
    created_or_replaced = False
    if destination.is_file():
        existing_valid = True
        try:
            _inspect_valid_video(
                destination,
                require_audio=bool(plan["shared_settings"].get("native_audio", True)),
            )
        except ValueError:
            existing_valid = False
        if existing_valid and _file_sha256(destination) != _file_sha256(source):
            raise ValueError(
                f"{filename} already contains different bytes; choose the next attempt."
            )
        if not existing_valid:
            atomic_copy_file(source, destination)
            created_or_replaced = True
    else:
        atomic_copy_file(source, destination)
        created_or_replaced = True
    try:
        imported = import_workbench_video(
            project_path,
            shot_number=shot_number,
            attempt=attempt,
            provider_id=provider_id,
            original_filename=original_filename or source.name,
        )
    except Exception:
        if created_or_replaced:
            destination.unlink(missing_ok=True)
        raise
    return {
        **imported,
        "inbox_path": destination.relative_to(project_path).as_posix(),
        "download_original_name": original_filename or source.name,
    }


def confirm_workbench_destination(
    project_path: Path,
    *,
    shot_number: int,
    provider_id: str,
    source_rights_cleared: bool,
) -> dict[str, Any]:
    """Confirm upload rights for the exact provider and frozen reference bytes."""

    if not source_rights_cleared or not project_source_rights_cleared(project_path):
        raise ValueError(
            "Record a truthful source/adaptation rights basis in Story before confirming upload."
        )
    payload = provider_workbench_payload(
        project_path,
        source_rights_cleared=True,
        provider_id=provider_id,
    )
    shot = next(
        (item for item in payload["shots"] if int(item["shot_number"]) == shot_number),
        None,
    )
    if shot is None:
        raise ValueError(f"Shot {shot_number} is not in {PLAN_FILE}.")
    if not shot["source_exists"] or not shot["source_hash_matches"]:
        raise ValueError("The frozen source image is missing or changed; confirmation is blocked.")
    provider = payload["selected_provider"]
    references = list(shot["references"])
    if not references:
        raise ValueError("No exact selected references are available for this shot.")
    if not all(
        item.get("exists") is True and item.get("hash_matches") is True
        for item in references
    ):
        raise ValueError("A selected reference file is missing or its SHA-256 changed; confirmation is blocked.")
    return record_destination_rights_confirmation(
        project_path,
        stage="video",
        shot_number=shot_number,
        provider=str(provider["provider"]),
        model=str(payload["shared_settings"].get("model") or ""),
        site=str(provider["site"]),
        destination_url=str(provider["url"]),
        asset_ids=[str(item["candidate_id"]) for item in references],
        asset_paths=[str(item["path"]) for item in references],
        asset_hashes=[str(item["sha256"]) for item in references],
        notes=(
            "Manual workbench confirmation for the exact provider destination and "
            "the frozen reference IDs, paths, and SHA-256 hashes shown in the UI."
        ),
    )


def _require_attempt_eligible(
    project_path: Path,
    *,
    shot_number: int,
    attempt: int,
    provider_id: str,
) -> None:
    """Recompute every collection gate immediately before a server mutation."""

    payload = provider_workbench_payload(
        project_path,
        source_rights_cleared=project_source_rights_cleared(project_path),
        provider_id=provider_id,
    )
    shot = next(
        (item for item in payload["shots"] if int(item["shot_number"]) == shot_number),
        None,
    )
    if shot is None:
        raise ValueError(f"Shot {shot_number} is not in {PLAN_FILE}.")
    attempt_payload = next(
        (item for item in shot["attempts"] if int(item["attempt"]) == attempt),
        None,
    )
    if attempt_payload is None or attempt_payload.get("eligible_for_collection") is not True:
        blockers = [str(value) for value in shot.get("blockers", []) if str(value).strip()]
        detail = "; ".join(blockers[:6]) or "this is not the exact next eligible attempt"
        raise ValueError(
            f"Shot {shot_number} attempt {attempt} is locked by the current workbench state: {detail}."
        )


def _load_or_build_plan(project_path: Path) -> dict[str, Any]:
    path = project_path / PLAN_FILE
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
    else:
        raw = _generic_plan(project_path)
    if not isinstance(raw, Mapping) or raw.get("version") != PLAN_VERSION:
        raise ValueError(f"{PLAN_FILE} must be a version-{PLAN_VERSION} JSON object.")
    shots = raw.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValueError(f"{PLAN_FILE} requires at least one shot.")
    normalized_shots: list[dict[str, Any]] = []
    seen: set[int] = set()
    for value in shots:
        if not isinstance(value, Mapping):
            raise ValueError(f"Every {PLAN_FILE} shot must be an object.")
        shot_number = int(value.get("shot_number") or 0)
        if shot_number < 1 or shot_number in seen:
            raise ValueError(f"{PLAN_FILE} shot numbers must be unique positive integers.")
        seen.add(shot_number)
        source_image = str(value.get("source_image") or "").strip().replace("\\", "/")
        source_sha256 = str(value.get("source_sha256") or "").lower()
        if (
            not source_image
            or len(source_sha256) != 64
            or any(character not in "0123456789abcdef" for character in source_sha256)
        ):
            raise ValueError(f"Shot {shot_number} requires source_image and source_sha256.")
        _project_file(project_path, source_image)
        try:
            max_attempts = int(value.get("max_attempts") or 1)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Shot {shot_number} max_attempts must be an integer.") from exc
        if max_attempts < 1 or max_attempts > MAX_MANUAL_ATTEMPTS:
            raise ValueError(
                f"Shot {shot_number} max_attempts must be between 1 and {MAX_MANUAL_ATTEMPTS}."
            )
        normalized_shots.append(
            {
                **dict(value),
                "shot_number": shot_number,
                "source_image": source_image,
                "source_sha256": source_sha256,
                "max_attempts": max_attempts,
            }
        )
    order = [int(value) for value in raw.get("generation_order", [])]
    if sorted(order) != sorted(seen):
        raise ValueError(f"{PLAN_FILE} generation_order must contain every shot exactly once.")
    proof_shot = int(raw.get("proof_shot") or order[0])
    if proof_shot not in seen:
        raise ValueError(f"{PLAN_FILE} proof_shot must be present in shots.")
    inbox = str(raw.get("inbox") or "requests/provider_manual/inbox").replace("\\", "/")
    if not inbox.startswith("requests/") or not inbox.endswith("/inbox"):
        raise ValueError(f"{PLAN_FILE} inbox must be a dedicated requests/.../inbox directory.")
    inbox_path = _project_file(project_path, inbox)
    _require_non_symlinked_project_path(project_path, inbox)
    if inbox_path.exists() and not inbox_path.is_dir():
        raise ValueError(f"{PLAN_FILE} inbox must resolve to a directory.")
    shared = raw.get("shared_settings")
    if not isinstance(shared, Mapping):
        raise ValueError(f"{PLAN_FILE} shared_settings must be an object.")
    filename_template = str(
        raw.get("filename_template")
        or "shot_{shot:03d}_provider_v{attempt:03d}.mp4"
    )
    candidate_id_template = str(
        raw.get("candidate_id_template")
        or "shot_{shot:03d}_provider_v{attempt:03d}"
    )
    expanded_filenames: set[str] = set()
    expanded_candidate_ids: set[str] = set()
    for shot in normalized_shots:
        for attempt in range(1, int(shot["max_attempts"]) + 1):
            filename = _format_template(
                filename_template,
                int(shot["shot_number"]),
                attempt,
            )
            if Path(filename).suffix.lower() != ".mp4" or len(filename) > 180:
                raise ValueError("Manual generation filenames must be unique .mp4 names up to 180 characters.")
            candidate_id = validate_candidate_id(
                _format_template(
                    candidate_id_template,
                    int(shot["shot_number"]),
                    attempt,
                )
            )
            if filename in expanded_filenames or candidate_id in expanded_candidate_ids:
                raise ValueError("Manual generation templates must produce unique filenames and candidate IDs.")
            expanded_filenames.add(filename)
            expanded_candidate_ids.add(candidate_id)
    providers = raw.get("providers")
    if not isinstance(providers, list) or not providers:
        raise ValueError(f"{PLAN_FILE} requires at least one manual provider destination.")
    normalized_providers = [
        _normalize_provider(raw, item)
        for item in providers
        if isinstance(item, Mapping)
    ]
    if len(normalized_providers) != len(providers):
        raise ValueError(f"Every {PLAN_FILE} provider must be an object.")
    provider_ids = [item["id"] for item in normalized_providers]
    if len(set(provider_ids)) != len(provider_ids):
        raise ValueError(f"{PLAN_FILE} provider IDs must be unique.")
    return {
        **dict(raw),
        "proof_shot": proof_shot,
        "generation_order": order,
        "inbox": inbox,
        "filename_template": filename_template,
        "candidate_id_template": candidate_id_template,
        "shared_settings": dict(shared),
        "shots": normalized_shots,
        "providers": normalized_providers,
    }


def _selected_provider(plan: Mapping[str, Any], provider_id: str) -> dict[str, str]:
    providers = list(plan.get("providers", []))
    if not providers:
        raise ValueError(f"{PLAN_FILE} requires at least one manual provider destination.")
    wanted = provider_id.strip() or str(providers[0].get("id") or "")
    selected = next(
        (item for item in providers if str(item.get("id") or "") == wanted),
        None,
    )
    if selected is None:
        raise ValueError(f"Unknown manual provider destination: {wanted}")
    return _normalize_provider(plan, selected)


def _normalize_provider(
    plan: Mapping[str, Any],
    value: Mapping[str, Any],
) -> dict[str, str]:
    identifier = str(value.get("id") or "").strip()
    label = str(value.get("label") or identifier).strip()
    url = str(value.get("url") or "").strip()
    if not identifier or not label or not url.startswith("https://"):
        raise ValueError(
            f"Every {PLAN_FILE} provider requires id, label, and an HTTPS destination URL."
        )
    return {
        "id": identifier,
        "label": label,
        "provider": str(value.get("provider") or label).strip(),
        "site": str(value.get("site") or label).strip(),
        "url": url,
        "workflow": str(value.get("workflow") or "Image to video").strip(),
        "family": str(plan.get("provider_family") or "manual video provider").strip(),
    }


def _generic_plan(project_path: Path) -> dict[str, Any]:
    profile = load_production_profile(project_path)
    video_choice = profile["stages"]["video"]
    rows = _csv_rows(project_path / "video_prompts.csv")
    shots: list[dict[str, Any]] = []
    for row in rows:
        shot_number = int(row.get("shot_number") or 0)
        source_relative = str(row.get("source_image") or "").replace("\\", "/")
        source = _project_file(project_path, source_relative)
        if shot_number < 1 or not source.is_file():
            continue
        prompt = str(row.get("prompt") or "")
        shots.append(
            {
                "shot_number": shot_number,
                "source_image": source_relative,
                "source_sha256": _file_sha256(source),
                "max_attempts": 3,
                "prompt_en": prompt,
                "prompt_zh": prompt,
                "acceptance": [
                    "Character, wardrobe, scene, and prop continuity match the selected references.",
                    "Motion is continuous and physically usable.",
                    "Any requested speech and native sound are natural and synchronized.",
                ],
            }
        )
    if not shots:
        raise ValueError("A provider workbench requires selected source images in video_prompts.csv.")
    order = [int(item["shot_number"]) for item in shots]
    return {
        "version": PLAN_VERSION,
        "title": "Manual video generation",
        "provider_family": video_choice.get("provider") or "manual video provider",
        "providers": [
            {
                "id": "configured",
                "label": video_choice.get("site") or video_choice.get("provider") or "Configured provider",
                "url": video_choice.get("url") or "",
                "workflow": "Image to video",
            }
        ],
        "proof_shot": order[0],
        "generation_order": order,
        "inbox": "requests/provider_manual/inbox",
        "filename_template": "shot_{shot:03d}_provider_v{attempt:03d}.mp4",
        "candidate_id_template": "shot_{shot:03d}_provider_v{attempt:03d}",
        "shared_settings": {
            "mode": "image_to_video",
            "model": video_choice.get("model") or "",
            "aspect_ratio": video_choice.get("aspect_ratio") or "16:9",
            "resolution": video_choice.get("resolution") or "",
            "generation_duration_seconds": video_choice.get("duration_seconds") or 5,
            "candidate_count": video_choice.get("candidate_count") or 1,
            "native_audio": video_choice.get("audio_disposition") == "native_audio",
            "payment_rule": "Review current terms, price, and allowance before every manual submission.",
        },
        "postprocess": {},
        "shots": shots,
    }


def _shot_completion(
    project_path: Path,
    shot_number: int,
    candidates: Sequence[Mapping[str, Any]],
    continuity: Mapping[str, Any],
    *,
    plan: Mapping[str, Any],
    spec: Mapping[str, Any],
    native_audio: bool,
) -> dict[str, Any]:
    selected = next(
        (
            item
            for item in candidates
            if item.get("asset_type") == "video_clip"
            and int(item.get("shot_number") or 0) == shot_number
            and item.get("status") == "selected"
        ),
        None,
    )
    review = None
    for shot_review in continuity.get("shot_reviews", []):
        if int(shot_review.get("shot_number") or 0) != shot_number:
            continue
        review = next(
            (
                item
                for item in shot_review.get("candidate_reviews", [])
                if selected and item.get("candidate_id") == selected.get("candidate_id")
            ),
            None,
        )
        break
    continuity_motion = bool(
        review
        and review.get("reviewed") is True
        and review.get("motion_reviewed") is True
        and not review.get("drift_labels")
        and not review.get("motion_issues")
    )
    sound = str((selected or {}).get("sound_disposition") or "")
    native_audio_reviewed = sound == "native_audio_accepted" if native_audio else sound in {
        "intentionally_silent",
        "native_audio_accepted",
    }
    selected_media = dict((selected or {}).get("media") or {})
    technical_blockers: list[str] = []
    if selected:
        if not _candidate_matches_frozen_attempt(
            project_path,
            selected,
            shot_number=shot_number,
            candidates=candidates,
            continuity=continuity,
            plan=plan,
            spec=spec,
        ):
            technical_blockers.append(
                "Selected clip does not match a current frozen workbench attempt, exact reference set, destination confirmation, and provenance identity."
            )
        relative = str(selected.get("path") or "")
        expected_hash = str(selected_media.get("sha256") or "").lower()
        try:
            selected_path = _project_file(project_path, relative)
        except ValueError:
            selected_path = Path()
        if not selected_path.is_file():
            technical_blockers.append("Selected clip file is missing.")
        elif not expected_hash or _file_sha256(selected_path) != expected_hash:
            technical_blockers.append("Selected clip bytes no longer match the imported SHA-256.")
        width = int(selected_media.get("width") or 0)
        height = int(selected_media.get("height") or 0)
        duration = float(selected_media.get("duration_seconds") or 0)
        target_duration = float(
            plan.get("shared_settings", {}).get("generation_duration_seconds")
            or spec.get("duration_seconds")
            or 0
        )
        if width <= 0 or height <= 0 or abs((width / height) - (16 / 9)) > 0.025:
            technical_blockers.append("Selected clip must be a decodable 16:9 video.")
        resolution_policy = str(plan.get("shared_settings", {}).get("resolution") or "").casefold()
        if "1080" in resolution_policy and (width < 1920 or height < 1080):
            technical_blockers.append("Selected clip is below the frozen 1920x1080 source-quality policy.")
        if target_duration > 0 and duration + 0.12 < target_duration:
            technical_blockers.append(
                f"Selected clip is {duration:g}s but the frozen provider generation requires {target_duration:g}s before trimming."
            )
        if native_audio and selected_media.get("has_audio") is not True:
            technical_blockers.append("Selected clip has no verified native-audio stream.")
    technical_eligible = bool(selected) and not technical_blockers
    return {
        "selected_candidate": dict(selected) if selected else None,
        "continuity_motion_reviewed": continuity_motion,
        "native_audio_reviewed": native_audio_reviewed,
        "technical_eligible": technical_eligible,
        "technical_blockers": technical_blockers,
        "selected_media": selected_media,
        "complete": bool(
            selected
            and continuity_motion
            and native_audio_reviewed
            and technical_eligible
        ),
    }


def _shot_references(
    project_path: Path,
    shot_number: int,
    source_path: str,
    candidates: Sequence[Mapping[str, Any]],
    continuity: Mapping[str, Any],
) -> list[dict[str, Any]]:
    by_id = {str(item.get("candidate_id") or ""): item for item in candidates}
    ids: list[str] = []
    style = continuity.get("style_lock", {})
    ids.extend(str(value) for value in style.get("reference_candidate_ids", []))
    character_ids: set[str] = set()
    for shot_review in continuity.get("shot_reviews", []):
        if int(shot_review.get("shot_number") or 0) == shot_number:
            character_ids.update(str(value) for value in shot_review.get("character_ids", []))
    for lock in continuity.get("character_locks", []):
        if str(lock.get("character_id") or "") in character_ids:
            ids.extend(str(value) for value in lock.get("reference_candidate_ids", []))
    source = next(
        (
            item
            for item in candidates
            if item.get("asset_type") == "storyboard"
            and item.get("status") == "selected"
            and str(item.get("path") or "") == source_path
        ),
        None,
    )
    rows: list[Mapping[str, Any]] = [source] if source else []
    rows.extend(by_id[value] for value in ids if value in by_id)
    result = []
    seen: set[str] = set()
    for item in rows:
        candidate_id = str(item.get("candidate_id") or "")
        if not candidate_id or candidate_id in seen:
            continue
        seen.add(candidate_id)
        relative_path = str(item.get("path") or "")
        expected_sha256 = str((item.get("media") or {}).get("sha256") or "").lower()
        reference_path: Path | None = None
        try:
            reference_path = _project_file(project_path, relative_path)
        except ValueError:
            pass
        exists = bool(reference_path and reference_path.is_file())
        actual_sha256 = _file_sha256(reference_path) if exists and reference_path else ""
        result.append(
            {
                "candidate_id": candidate_id,
                "path": relative_path,
                "sha256": expected_sha256,
                "actual_sha256": actual_sha256,
                "exists": exists,
                "hash_matches": bool(
                    expected_sha256
                    and actual_sha256
                    and expected_sha256 == actual_sha256
                ),
            }
        )
    return result


def _generation_settings(
    plan: Mapping[str, Any],
    spec: Mapping[str, Any],
    provider: Mapping[str, str],
    *,
    attempt: int,
    references: Sequence[Mapping[str, Any]],
    confirmation_id: str,
) -> dict[str, Any]:
    return {
        **dict(plan["shared_settings"]),
        "prompt_en": str(spec.get("prompt_en") or ""),
        "prompt_zh": str(spec.get("prompt_zh") or ""),
        "source_image": str(spec["source_image"]),
        "source_sha256": str(spec.get("source_sha256") or "").lower(),
        "references": [
            {
                "candidate_id": str(item.get("candidate_id") or ""),
                "path": str(item.get("path") or ""),
                "sha256": str(item.get("sha256") or "").lower(),
            }
            for item in references
        ],
        "destination_rights_confirmation_id": str(confirmation_id),
        "attempt": int(attempt),
        "manual_only": True,
        "provider_id": str(provider["id"]),
        "provider_site": str(provider["site"]),
        "provider_url": str(provider["url"]),
    }


def _settings_sha256(settings: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(dict(settings), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _candidate_matches_frozen_attempt(
    project_path: Path,
    candidate: Mapping[str, Any],
    *,
    shot_number: int,
    candidates: Sequence[Mapping[str, Any]],
    continuity: Mapping[str, Any],
    plan: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> bool:
    candidate_id = str(candidate.get("candidate_id") or "")
    max_attempts = int(spec.get("max_attempts") or 1)
    attempt = next(
        (
            value
            for value in range(1, max_attempts + 1)
            if _format_template(str(plan["candidate_id_template"]), shot_number, value)
            == candidate_id
        ),
        None,
    )
    if attempt is None:
        return False
    provenance = candidate.get("provenance")
    media = candidate.get("media")
    if not isinstance(provenance, Mapping) or not isinstance(media, Mapping):
        return False
    recorded_settings = provenance.get("settings")
    if not isinstance(recorded_settings, Mapping):
        return False
    provider_id = str(recorded_settings.get("provider_id") or "")
    try:
        provider = _selected_provider(plan, provider_id)
    except ValueError:
        return False
    references = _shot_references(
        project_path,
        shot_number,
        str(spec["source_image"]),
        candidates,
        continuity,
    )
    if not references or not all(
        item.get("exists") is True and item.get("hash_matches") is True
        for item in references
    ):
        return False
    confirmation = matching_exact_destination_rights_confirmation(
        load_production_profile(project_path),
        stage="video",
        shot_number=shot_number,
        provider=str(provider["provider"]),
        model=str(plan["shared_settings"].get("model") or ""),
        site=str(provider["site"]),
        destination_url=str(provider["url"]),
        references=references,
    )
    if confirmation is None:
        return False
    expected_settings = _generation_settings(
        plan,
        spec,
        provider,
        attempt=attempt,
        references=references,
        confirmation_id=str(confirmation.get("confirmation_id") or ""),
    )
    expected_hash = _settings_sha256(expected_settings)
    file_sha256 = str(media.get("sha256") or "").lower()
    return bool(
        dict(recorded_settings) == expected_settings
        and _existing_import_matches(
            project_path,
            candidate,
            shot_number=shot_number,
            attempt=attempt,
            provider=provider,
            model=str(plan["shared_settings"].get("model") or ""),
            settings=expected_settings,
            input_hash=expected_hash,
            file_sha256=file_sha256,
        )
    )


def _attempt_payload(
    project_path: Path,
    plan: Mapping[str, Any],
    shot_number: int,
    attempt: int,
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    filename = _format_template(str(plan["filename_template"]), shot_number, attempt)
    candidate_id = _format_template(str(plan["candidate_id_template"]), shot_number, attempt)
    inbox_relative = f"{plan['inbox']}/{filename}"
    inbox_path = _project_file(project_path, inbox_relative)
    imported = next(
        (item for item in candidates if item.get("candidate_id") == candidate_id),
        None,
    )
    imported_path: Path | None = None
    imported_media = dict((imported or {}).get("media") or {})
    if imported:
        try:
            imported_path = _project_file(project_path, str(imported.get("path") or ""))
        except ValueError:
            imported_path = None
    expected_import_hash = str(imported_media.get("sha256") or "").lower()
    provenance = (imported or {}).get("provenance", {})
    if not isinstance(provenance, Mapping):
        provenance = {}
    imported_hash_matches = bool(
        imported_path
        and imported_path.is_file()
        and expected_import_hash
        and _file_sha256(imported_path) == expected_import_hash
    )
    return {
        "attempt": attempt,
        "filename": filename,
        "candidate_id": candidate_id,
        "inbox_path": inbox_relative,
        "inbox_absolute_path": str(inbox_path),
        "inbox_ready": inbox_path.is_file(),
        "inbox_bytes": inbox_path.stat().st_size if inbox_path.is_file() else 0,
        "imported": imported is not None,
        "imported_path": str((imported or {}).get("path") or ""),
        "candidate_status": str((imported or {}).get("status") or ""),
        "imported_provider": str((imported or {}).get("provider") or ""),
        "imported_provider_id": str(provenance.get("provider_id") or ""),
        "imported_model": str(provenance.get("model") or ""),
        "original_filename": str(provenance.get("original_filename") or ""),
        "media": imported_media,
        "imported_hash_matches": imported_hash_matches,
    }


def _operator_status(
    *,
    completion: Mapping[str, Any],
    attempts: Sequence[Mapping[str, Any]],
    dependency_locked: bool,
    can_generate: bool,
) -> str:
    if completion["complete"]:
        return "accepted"
    if completion["selected_candidate"] and not completion["technical_eligible"]:
        return "technical_review_failed"
    if completion["selected_candidate"] and not completion["continuity_motion_reviewed"]:
        return "motion_review_pending"
    if completion["selected_candidate"] and not completion["native_audio_reviewed"]:
        return "native_audio_review_pending"
    if any(
        item.get("inbox_ready") and item.get("eligible_for_collection") is True
        for item in attempts
    ):
        return "download_ready_to_import"
    if can_generate:
        return "ready_to_generate"
    if any(
        item["imported"] and str(item.get("candidate_status") or "") != "rejected"
        for item in attempts
    ):
        return "selection_pending"
    if dependency_locked:
        return "proof_locked"
    return "blocked"


def _attempt_explicitly_needs_retry(
    attempt: Mapping[str, Any] | None,
    continuity: Mapping[str, Any],
    shot_number: int,
) -> bool:
    if not attempt:
        return True
    status = str(attempt.get("candidate_status") or "")
    if status == "rejected":
        return True
    if status != "needs_review":
        return False
    candidate_id = str(attempt.get("candidate_id") or "")
    for shot_review in continuity.get("shot_reviews", []):
        if int(shot_review.get("shot_number") or 0) != shot_number:
            continue
        for review in shot_review.get("candidate_reviews", []):
            if review.get("candidate_id") == candidate_id:
                return bool(str(review.get("retry_reason") or "").strip())
    return False


def _next_action(
    shots: Sequence[Mapping[str, Any]],
    post_steps: Sequence[Mapping[str, Any]],
    source_rights_cleared: bool,
) -> dict[str, Any]:
    if not source_rights_cleared:
        return {
            "code": "record_source_rights",
            "label": "Record source/adaptation rights in Story",
            "view": "story",
        }
    priority = {
        "download_ready_to_import": 0,
        "selection_pending": 1,
        "motion_review_pending": 2,
        "native_audio_review_pending": 3,
        "technical_review_failed": 3,
        "ready_to_generate": 4,
        "blocked": 5,
        "proof_locked": 6,
        "accepted": 9,
    }
    unfinished = sorted(
        (item for item in shots if not item["complete"]),
        key=lambda item: (priority.get(str(item["status"]), 8), int(item["order"])),
    )
    if unfinished:
        shot = unfinished[0]
        status = str(shot["status"])
        labels = {
            "download_ready_to_import": "Import the downloaded MP4",
            "selection_pending": "Select the best imported candidate in Shots",
            "motion_review_pending": "Approve continuity and real motion in Shots",
            "native_audio_review_pending": "Play the full clip and accept native audio",
            "technical_review_failed": "Reject or replace the clip that failed source-quality checks",
            "ready_to_generate": "Generate this shot manually",
            "proof_locked": "Finish the proof shot first",
            "blocked": "Resolve this shot's upload blockers",
        }
        selected_candidate_id = str(
            (shot.get("selected_candidate") or {}).get("candidate_id") or ""
        )
        if not selected_candidate_id and status == "selection_pending":
            unresolved = next(
                (
                    item
                    for item in reversed(list(shot.get("attempts", [])))
                    if item.get("imported")
                    and str(item.get("candidate_status") or "") != "rejected"
                ),
                {},
            )
            selected_candidate_id = str(unresolved.get("candidate_id") or "")
        return {
            "code": status,
            "label": f"Shot {shot['shot_number']}: {labels.get(status, 'continue review')}",
            "view": "generate" if status in {"ready_to_generate", "download_ready_to_import", "blocked", "proof_locked"} else "shots",
            "shot_number": int(shot["shot_number"]),
            "candidate_id": selected_candidate_id,
        }
    next_step = next((item for item in post_steps if not item["complete"]), None)
    return {
        "code": str((next_step or {}).get("id") or "complete"),
        "label": str((next_step or {}).get("label") or "Pipeline complete"),
        "view": "edit",
    }


def _step(identifier: str, label: str, complete: bool) -> dict[str, Any]:
    return {"id": identifier, "label": label, "complete": bool(complete)}


def _edit_selected_clips_current(
    project_path: Path,
    edit_plan: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    plan: Mapping[str, Any],
) -> bool:
    clips = edit_plan.get("clips", [])
    if not isinstance(clips, list) or not clips:
        return False
    expected_shots = sorted(int(item["shot_number"]) for item in plan.get("shots", []))
    if len(clips) != len(expected_shots):
        return False
    actual_shots = [
        int(clip.get("shot_number") or 0) if isinstance(clip, Mapping) else 0
        for clip in clips
    ]
    if actual_shots != expected_shots:
        return False
    postprocess = plan.get("postprocess", {})
    if not isinstance(postprocess, Mapping):
        postprocess = {}
    duration_map = postprocess.get("shot_durations_seconds", {})
    if not isinstance(duration_map, Mapping):
        duration_map = {}
    selected_by_path = {
        str(item.get("path") or ""): item
        for item in candidates
        if item.get("asset_type") == "video_clip" and item.get("status") == "selected"
    }
    for clip, shot_number in zip(clips, expected_shots):
        if not isinstance(clip, Mapping):
            return False
        relative = str(clip.get("video_asset") or "")
        candidate = selected_by_path.get(relative)
        if candidate is None or int(candidate.get("shot_number") or 0) != shot_number:
            return False
        expected_duration = float(
            duration_map.get(str(shot_number))
            or next(
                (
                    item.get("duration_seconds")
                    for item in plan.get("shots", [])
                    if int(item.get("shot_number") or 0) == shot_number
                ),
                0,
            )
            or 0
        )
        actual_duration = _seconds_value(
            clip.get("duration_seconds") or clip.get("duration")
        )
        if actual_duration is None:
            return False
        if expected_duration <= 0 or abs(actual_duration - expected_duration) > 0.001:
            return False
        media = candidate.get("media", {})
        expected = str(media.get("sha256") or "") if isinstance(media, Mapping) else ""
        try:
            path = _project_file(project_path, relative)
        except ValueError:
            return False
        if not path.is_file() or not expected or _file_sha256(path) != expected:
            return False
    return True


def _seconds_value(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if float(value) >= 0 else None
    text = str(value or "").strip().casefold()
    if text.endswith("s"):
        text = text[:-1].strip()
    try:
        result = float(text)
    except ValueError:
        parts = text.split(":")
        if len(parts) != 3:
            return None
        try:
            result = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        except ValueError:
            return None
    return result if result >= 0 else None


def _subtitle_exports_current(project_path: Path) -> bool:
    manifest = _json_object(project_path / "assets" / "exports" / "subtitles.manifest.json")
    if manifest.get("subtitle_input_sha256") != subtitle_input_sha256(project_path):
        return False
    outputs = manifest.get("outputs", {})
    if not isinstance(outputs, Mapping):
        return False
    for fmt in ("srt", "vtt"):
        item = outputs.get(fmt)
        if not isinstance(item, Mapping):
            return False
        relative = str(item.get("path") or "")
        expected = str(item.get("sha256") or "")
        try:
            path = _project_file(project_path, relative)
        except ValueError:
            return False
        if path.suffix.lower() != f".{fmt}" or not path.is_file():
            return False
        if not expected or _file_sha256(path) != expected:
            return False
    return True


def _format_template(template: str, shot_number: int, attempt: int) -> str:
    try:
        value = template.format(shot=shot_number, attempt=attempt)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Manual generation filename/candidate template is invalid.") from exc
    if not value or Path(value).name != value or value in {".", ".."}:
        raise ValueError("Manual generation templates must produce one filename-safe value.")
    return value


def _require_non_symlinked_project_path(project_path: Path, relative: str) -> None:
    current = project_path.resolve()
    for component in Path(relative).parts:
        current = current / component
        if current.is_symlink():
            raise ValueError("Manual generation inbox paths cannot contain symbolic links.")


def _inspect_valid_video(path: Path, *, require_audio: bool) -> dict[str, object]:
    facts = media_tools.inspect_media_file(path, declared_mime="video/mp4")
    try:
        duration = float(facts.get("duration_seconds") or 0)
        width = int(facts.get("width") or 0)
        height = int(facts.get("height") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("The selected MP4 has invalid media metadata.") from exc
    if (
        duration <= 0
        or width <= 0
        or height <= 0
        or not str(facts.get("video_codec") or "").strip()
    ):
        raise ValueError("The selected file is not a decodable MP4 video; download or generate it again.")
    if require_audio and facts.get("has_audio") is not True:
        raise ValueError("This workbench requires a native-audio video, but the selected MP4 has no audio stream.")
    return facts


def _existing_import_matches(
    project_path: Path,
    existing: Mapping[str, Any],
    *,
    shot_number: int,
    attempt: int,
    provider: Mapping[str, str],
    model: str,
    settings: Mapping[str, Any],
    input_hash: str,
    file_sha256: str,
) -> bool:
    provenance = existing.get("provenance")
    media = existing.get("media")
    if not isinstance(provenance, Mapping) or not isinstance(media, Mapping):
        return False
    try:
        recorded_attempt = int(provenance.get("attempt_number") or 0)
        recorded_shot = int(existing.get("shot_number") or 0)
        imported_path = _project_file(project_path, str(existing.get("path") or ""))
    except (TypeError, ValueError):
        return False
    if not imported_path.is_file() or _file_sha256(imported_path) != file_sha256:
        return False
    return bool(
        existing.get("asset_type") == "video_clip"
        and recorded_shot == shot_number
        and str(existing.get("provider") or "") == str(provider["provider"])
        and str(provenance.get("provider_id") or "") == str(provider["provider"])
        and str(provenance.get("model") or "") == model
        and recorded_attempt == attempt
        and str(provenance.get("input_hash") or "") == input_hash
        and provenance.get("settings") == dict(settings)
        and str(media.get("sha256") or "") == file_sha256
    )


def _video_asset_files(project_path: Path) -> set[Path]:
    root = project_path / "assets" / "video_clips"
    if not root.is_dir():
        return set()
    project_root = project_path.resolve()
    try:
        root.resolve().relative_to(project_root)
    except ValueError:
        return set()
    result: set[Path] = set()
    for item in root.rglob("*"):
        if not item.is_file() or item.is_symlink():
            continue
        try:
            item.resolve().relative_to(project_root)
        except ValueError:
            continue
        result.add(item.absolute())
    return result


def _project_file(project_path: Path, relative: str) -> Path:
    if not relative:
        raise ValueError("Project-relative path is required.")
    root = project_path.resolve()
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Project path escapes the project root: {relative}") from exc
    return target


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def _csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]
