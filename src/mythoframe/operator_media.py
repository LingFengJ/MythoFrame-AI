"""Durable, provider-neutral image/video/audio operator handoffs."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mythoframe.jobs import Job
from mythoframe.production import confirmation_covers_references
from mythoframe.provider_runtime import redact_log_text, redact_value
from mythoframe.storage import atomic_write_text, project_locked


HANDOFF_VERSION = 1
MEDIA_ROLES = ("image", "video", "audio")
_UNSELECTED_TARGETS = {"", "pending", "tbd", "to_be_determined", "unselected"}


@project_locked
def create_media_handoff(project_path: Path, job: Job) -> dict[str, Any]:
    if job.project_slug != project_path.name:
        raise ValueError("Media handoff job belongs to a different project.")
    if not job.kind.startswith("asset:"):
        raise ValueError(f"Not a media operator job: {job.kind}")
    role = job.kind.split(":", 1)[1]
    if role not in MEDIA_ROLES:
        raise ValueError(f"Unsupported media role: {role}")

    pending = project_path / "requests" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    handoff_id = f"job-{job.id}_{role}"
    json_path = pending / f"{handoff_id}.handoff.json"
    markdown_path = pending / f"{handoff_id}.handoff.md"
    if json_path.exists():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload

    reference_values: list[object] = []
    exact_snapshot = job.input.get("reference_snapshot", [])
    if isinstance(exact_snapshot, list) and exact_snapshot:
        reference_values.extend(exact_snapshot)
    else:
        locked_references = job.input.get("locked_references", [])
        if isinstance(locked_references, list):
            reference_values.extend(locked_references)
        reference_values.extend(
            _scoped_reference_values(
                job.input.get("reference_assets", []),
                scope="shot_reference",
            )
        )
    source_image = str(job.input.get("source_image") or "")
    if source_image and not exact_snapshot:
        reference_values.append(
            {
                "path": source_image,
                "candidate_ids": [
                    str(job.input.get("source_image_candidate_id") or "")
                ],
                "scopes": ["source_image"],
            }
        )
    references = _reference_records(project_path, reference_values)
    if exact_snapshot:
        _assert_reference_snapshot_unchanged(exact_snapshot, references)
    if role == "video" and not source_image:
        raise ValueError("A video operator handoff requires a selected source image.")

    target_provider = str(
        job.input.get("target_provider") or job.input.get("target_site") or ""
    )
    target_model = str(job.input.get("target_model") or job.model or "")
    settings = _sanitize(job.settings)
    rights_confirmation = job.input.get("rights_confirmation", {})
    rights_confirmed = bool(
        job.input.get("destination_rights_confirmed")
        and confirmation_covers_references(
            rights_confirmation if isinstance(rights_confirmation, dict) else {},
            references,
        )
    )
    paid = bool(job.input.get("paid"))
    payload: dict[str, Any] = {
        "handoff_version": HANDOFF_VERSION,
        "handoff_id": handoff_id,
        "job_id": job.id,
        "project_slug": project_path.name,
        "role": role,
        "shot_number": job.shot_number,
        "operator_mode": job.provider,
        "target": {
            "provider": target_provider,
            "site": str(job.input.get("target_site") or target_provider),
            "model": target_model,
            "url": str(job.input.get("target_url") or ""),
        },
        "prompt": str(job.input.get("prompt") or ""),
        "prompt_snapshot": _sanitize(job.input.get("prompt_snapshot", {})),
        "input_hash": job.input_hash,
        "settings": settings,
        "candidate_count": max(1, int(job.input.get("candidate_count") or job.candidate_limit)),
        "source_image": source_image,
        "references": references,
        "expected": {
            "asset_type": str(
                job.input.get("expected_asset_type")
                or {"image": "storyboard", "video": "video_clip", "audio": "voice"}[role]
            ),
            "formats": list(job.input.get("expected_formats") or _default_formats(role)),
            "download_originals": True,
            "link_imports_to_job_id": job.id,
            "line_id": job.input.get("line_id"),
            "cue_id": str(job.input.get("cue_id") or ""),
        },
        "cost": {
            "paid": paid,
            "estimate_note": job.estimated_cost,
            "estimated_amount": job.estimated_cost_amount,
            "currency": job.cost_currency,
        },
        "policy_review": {
            "terms_reviewed": bool(job.input.get("terms_reviewed")),
            "terms_reviewed_utc": str(job.input.get("terms_reviewed_utc") or ""),
            "pricing_reviewed": bool(job.input.get("pricing_reviewed")),
            "pricing_reviewed_utc": str(job.input.get("pricing_reviewed_utc") or ""),
            "terms_url": str(job.input.get("terms_url") or ""),
            "pricing_url": str(job.input.get("pricing_url") or ""),
            "rights_confirmation_id": str(
                rights_confirmation.get("confirmation_id") or ""
            )
            if isinstance(rights_confirmation, dict)
            else "",
        },
        "checkpoints": {
            "provider_and_model_selected": _target_selected(target_provider, target_model),
            "terms_and_pricing_reviewed": bool(
                job.input.get("terms_reviewed") and job.input.get("pricing_reviewed")
            ),
            "exact_destination_upload_rights_confirmed": rights_confirmed,
            "paid_submission_approved": not paid,
            "submitted": False,
            "remote_request_id_recorded": False,
            "originals_downloaded": False,
            "linked_imports_complete": False,
            "creative_review_complete": False,
        },
        "operator_notes": str(job.input.get("operator_notes") or ""),
        "created_utc": job.created_utc,
    }
    if role in {"image", "video"}:
        payload["reference_candidate_ids"] = _reference_candidate_ids(references)
        payload["locked_reference_candidate_ids"] = _ordered_strings(
            job.input.get("locked_reference_candidate_ids", [])
        )
    safe_payload = _sanitize(payload)
    atomic_write_text(json_path, json.dumps(safe_payload, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(markdown_path, _handoff_markdown(safe_payload))
    return safe_payload


@project_locked
def complete_media_handoff(
    project_path: Path,
    job_id: str,
    role: str,
    *,
    candidate_ids: list[str],
) -> tuple[Path, ...]:
    if role not in MEDIA_ROLES:
        raise ValueError(f"Unsupported media role: {role}")
    handoff_id = f"job-{job_id}_{role}"
    pending = project_path / "requests" / "pending"
    completed = project_path / "requests" / "completed"
    completed.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    json_path = pending / f"{handoff_id}.handoff.json"
    if json_path.exists():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        checkpoints = payload.setdefault("checkpoints", {})
        checkpoints["linked_imports_complete"] = True
        payload["imported_candidate_ids"] = candidate_ids
        atomic_write_text(json_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        atomic_write_text(
            pending / f"{handoff_id}.handoff.md",
            _handoff_markdown(payload),
        )
    for suffix in ("handoff.json", "handoff.md"):
        source = pending / f"{handoff_id}.{suffix}"
        destination = completed / source.name
        if source.exists():
            source.replace(destination)
            moved.append(destination)
        elif destination.exists():
            moved.append(destination)
    return tuple(moved)


@project_locked
def cancel_media_handoff(
    project_path: Path,
    job_id: str,
    role: str,
    *,
    reason: str = "Operator task cancelled locally.",
) -> tuple[Path, ...]:
    """Archive a cancelled handoff so no stale pending packet remains actionable."""

    if role not in MEDIA_ROLES:
        raise ValueError(f"Unsupported media role: {role}")
    handoff_id = f"job-{job_id}_{role}"
    pending = project_path / "requests" / "pending"
    completed = project_path / "requests" / "completed"
    completed.mkdir(parents=True, exist_ok=True)
    json_name = f"{handoff_id}.handoff.json"
    markdown_name = f"{handoff_id}.handoff.md"
    pending_json = pending / json_name
    completed_json = completed / json_name
    payload_path = pending_json if pending_json.exists() else completed_json
    payload: dict[str, Any] | None = None
    if payload_path.exists():
        loaded = json.loads(payload_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected JSON object in {payload_path}")
        payload = loaded
        target = payload.get("target", {})
        if not isinstance(target, dict):
            target = {}
        checkpoints = payload.setdefault("checkpoints", {})
        if not isinstance(checkpoints, dict):
            raise ValueError(f"Expected checkpoints object in {payload_path}")
        checkpoints["provider_and_model_selected"] = _target_selected(
            str(target.get("provider") or ""),
            str(target.get("model") or ""),
        )
        checkpoints["cancelled"] = True
        payload["cancelled"] = True
        payload["cancelled_utc"] = str(payload.get("cancelled_utc") or _utc_stamp())
        payload["cancellation_reason"] = str(reason or "Operator task cancelled locally.")
        atomic_write_text(
            payload_path,
            json.dumps(_sanitize(payload), ensure_ascii=False, indent=2) + "\n",
        )

    pending_markdown = pending / markdown_name
    completed_markdown = completed / markdown_name
    markdown_path = pending_markdown if pending_markdown.exists() else completed_markdown
    if payload is not None:
        atomic_write_text(markdown_path, _handoff_markdown(_sanitize(payload)))
    elif markdown_path.exists():
        existing = markdown_path.read_text(encoding="utf-8")
        if "CANCELLED LOCALLY" not in existing:
            atomic_write_text(
                markdown_path,
                "# CANCELLED LOCALLY - DO NOT UPLOAD OR SUBMIT\n\n"
                f"{str(reason or 'Operator task cancelled locally.').strip()}\n\n"
                + existing,
            )

    moved: list[Path] = []
    for name in (json_name, markdown_name):
        source = pending / name
        destination = completed / name
        if source.exists():
            source.replace(destination)
            moved.append(destination)
        elif destination.exists():
            moved.append(destination)
    return tuple(moved)


def _reference_records(project_path: Path, values: object) -> list[dict[str, object]]:
    if not isinstance(values, list):
        return []
    records: dict[str, dict[str, object]] = {}
    for value in values:
        relative = str(value.get("path") if isinstance(value, dict) else value).strip()
        if not relative:
            continue
        relative = relative.replace("\\", "/")
        record = records.get(relative)
        if record is None:
            target = (project_path / relative).resolve()
            try:
                target.relative_to(project_path.resolve())
            except ValueError as exc:
                raise ValueError(f"Reference path escapes the project: {relative}") from exc
            digest = ""
            size = 0
            if target.is_file():
                digest = _sha256(target)
                size = target.stat().st_size
            record = {
                "path": relative,
                "sha256": digest,
                "bytes": size,
                "candidate_ids": [],
                "scopes": [],
                "entity_ids": [],
            }
            records[relative] = record
        if isinstance(value, dict):
            for field, singular in (
                ("candidate_ids", "candidate_id"),
                ("scopes", "scope"),
                ("entity_ids", "entity_id"),
            ):
                metadata = _ordered_strings(value.get(field, []))
                metadata.extend(
                    item
                    for item in _ordered_strings([value.get(singular)])
                    if item not in metadata
                )
                existing = record[field]
                if isinstance(existing, list):
                    existing.extend(item for item in metadata if item not in existing)
    return list(records.values())


def _assert_reference_snapshot_unchanged(
    expected: list[object],
    actual: list[dict[str, object]],
) -> None:
    expected_by_path = {
        str(item.get("path") or "").strip().replace("\\", "/"): item
        for item in expected
        if isinstance(item, dict) and str(item.get("path") or "").strip()
    }
    actual_by_path = {
        str(item.get("path") or "").strip().replace("\\", "/"): item
        for item in actual
        if str(item.get("path") or "").strip()
    }
    if set(expected_by_path) != set(actual_by_path):
        raise ValueError("The exact reference file set changed after the operator job was created.")
    for path, expected_item in expected_by_path.items():
        expected_hash = str(expected_item.get("sha256") or "").strip().lower()
        actual_hash = str(actual_by_path[path].get("sha256") or "").strip().lower()
        if not expected_hash or expected_hash != actual_hash:
            raise ValueError(
                f"Reference file hash changed or is unavailable after job creation: {path}"
            )


def _scoped_reference_values(values: object, *, scope: str) -> list[object]:
    if not isinstance(values, list):
        return []
    scoped: list[object] = []
    for value in values:
        if isinstance(value, dict):
            item = dict(value)
            scopes = _ordered_strings(item.get("scopes", []))
            scopes.extend(
                entry
                for entry in _ordered_strings([item.get("scope")])
                if entry not in scopes
            )
            if scope not in scopes:
                scopes.append(scope)
            item["scopes"] = scopes
            scoped.append(item)
        else:
            scoped.append({"path": value, "scopes": [scope]})
    return scoped


def _ordered_strings(values: object) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    ordered: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in ordered:
            ordered.append(text)
    return ordered


def _reference_candidate_ids(references: list[dict[str, object]]) -> list[str]:
    candidate_ids: list[str] = []
    for reference in references:
        for candidate_id in _ordered_strings(reference.get("candidate_ids", [])):
            if candidate_id not in candidate_ids:
                candidate_ids.append(candidate_id)
    return candidate_ids


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _default_formats(role: str) -> tuple[str, ...]:
    return {
        "image": ("png", "jpg", "webp"),
        "video": ("mp4", "mov", "webm"),
        "audio": ("wav", "mp3", "m4a"),
    }[role]


def _sanitize(value: Any) -> Any:
    value = redact_value(value)
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return redact_log_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_log_text(str(value))


def _target_selected(provider: str, model: str) -> bool:
    return (
        provider.strip().lower() not in _UNSELECTED_TARGETS
        and model.strip().lower() not in _UNSELECTED_TARGETS
    )


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _handoff_markdown(payload: dict[str, Any]) -> str:
    target = payload["target"]
    checkpoints = payload["checkpoints"]
    references = payload["references"]
    prompt_snapshot = (
        payload.get("prompt_snapshot", {})
        if isinstance(payload.get("prompt_snapshot"), dict)
        else {}
    )
    cancelled = bool(payload.get("cancelled"))
    reference_lines = "\n".join(
        _reference_markdown_line(item) for item in references
    ) or "- No reference files."
    positive_lines = _prompt_anchor_markdown(
        prompt_snapshot.get("positive_anchors", [])
    )
    negative_lines = _prompt_anchor_markdown(
        prompt_snapshot.get("negative_anchors", [])
    )
    labels = {
        "paid_submission_approved": "Payment Cleared (Unpaid Or Explicitly Approved)",
        "cancelled": "Cancelled Locally",
    }
    checkpoint_lines = "\n".join(
        f"- [{'x' if done else ' '}] {labels.get(label, label.replace('_', ' ').title())}"
        for label, done in checkpoints.items()
    )
    cancellation_notice = ""
    if cancelled:
        cancellation_notice = (
            "\n> **CANCELLED LOCALLY — DO NOT UPLOAD OR SUBMIT.** "
            f"{str(payload.get('cancellation_reason') or 'Operator task cancelled locally.').strip()}\n"
            f"> Archived: {str(payload.get('cancelled_utc') or 'unknown')}\n\n"
        )
    return (
        f"# MythoFrame Media Handoff: {payload['handoff_id']}\n\n"
        f"- Role: {payload['role']}\n"
        f"- Shot: {payload['shot_number']}\n"
        f"- Operator mode: {payload['operator_mode']}\n"
        f"- Target: {target['provider']} / {target['model']}\n"
        f"- URL: {target['url']}\n"
        f"- Candidate count: {payload['candidate_count']}\n"
        f"- Expected asset type: {payload['expected']['asset_type']}\n"
        f"- Audio line: {payload['expected'].get('line_id') or 'n/a'}\n"
        f"- Audio cue: {payload['expected'].get('cue_id') or 'n/a'}\n"
        f"- Link every imported file to job ID: `{payload['job_id']}`\n\n"
        f"{cancellation_notice}"
        "## Hard stop before upload or payment\n\n"
        f"{checkpoint_lines}\n\n"
        "Do not upload a reference until the exact-destination rights checkpoint is checked. "
        "Do not submit a paid generation until a current provider estimate is recorded and approved.\n\n"
        "## Prompt\n\n"
        f"{payload['prompt']}\n\n"
        "## Prompt snapshot\n\n"
        "### Positive continuity anchors\n\n"
        f"{positive_lines}\n\n"
        "### Negative continuity constraints\n\n"
        f"{negative_lines}\n\n"
        "## Exact reference snapshot\n\n"
        f"{reference_lines}\n\n"
        "## Operator sequence\n\n"
        "1. Review the provider/model, terms, privacy, pricing, and destination rights above.\n"
        "2. Open the target yourself or through an explicitly authorized Codex browser workflow.\n"
        "3. Copy the prompt/settings and upload only the listed reference hashes.\n"
        "4. Before any paid submit, record the displayed estimate and obtain approval.\n"
        "5. Record the provider request/task ID and download the original result files.\n"
        "6. In MythoFrame, use Import media and enter the linked job ID shown above.\n"
        "7. Compare candidates, record review notes, and select or reject each one.\n"
    )


def _prompt_anchor_markdown(value: object) -> str:
    if not isinstance(value, list):
        return "- None."
    lines: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            continue
        scope = str(item.get("scope") or "continuity").strip()
        entity = str(item.get("entity_id") or "").strip()
        label = f"{scope}:{entity}" if entity else scope
        lines.append(f"- **{label}**: {prompt}")
    return "\n".join(lines) or "- None."


def _reference_markdown_line(item: dict[str, Any]) -> str:
    details: list[str] = []
    candidate_ids = _ordered_strings(item.get("candidate_ids", []))
    scopes = _ordered_strings(item.get("scopes", []))
    if candidate_ids:
        details.append("IDs " + ", ".join(f"`{value}`" for value in candidate_ids))
    if scopes:
        details.append("scopes " + ", ".join(f"`{value}`" for value in scopes))
    suffix = f" — {'; '.join(details)}" if details else ""
    return (
        f"- `{item['path']}` — SHA-256 `{item['sha256'] or 'missing'}`"
        f"{suffix}"
    )
