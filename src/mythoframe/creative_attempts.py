"""File-first creative revisions and provider-neutral operator handoffs.

Creative attempts are deliberately separate from :mod:`mythoframe.jobs`.
Replaying a timed-out submission or retrying a failed download is a technical
job attempt; changing a prompt, reference set, or creative direction creates a
record here.  This distinction keeps the creative lineage intelligible even
when one creative decision needs several transport attempts.

Nothing in this module opens a browser, calls a provider, uploads a reference,
or authorizes payment.  It only freezes an operator-ready packet inside the
project.  All filesystem mutations are project-locked, atomic per file, and
optionally guarded by an optimistic project revision.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from mythoframe.continuity import load_continuity_review
from mythoframe.media import load_asset_manifest
from mythoframe.provider_runtime import redact_log_text, redact_value
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)


CREATIVE_ATTEMPTS_FILE = "creative_attempts.json"
CREATIVE_ATTEMPTS_VERSION = 1
CREATIVE_HANDOFF_VERSION = 1
CREATIVE_ATTEMPT_KIND = "creative_revision"
OUTPUT_ROLES = ("image", "video")
CREATIVE_STATUSES = (
    "ready_for_operator",
    "submitted",
    "candidates_imported",
    "selected",
    "rejected",
    "cancelled",
)
TERMINAL_CREATIVE_STATUSES = ("selected", "rejected", "cancelled")

_ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "ready_for_operator": ("submitted", "candidates_imported", "cancelled"),
    "submitted": ("candidates_imported", "cancelled"),
    "candidates_imported": ("selected", "rejected"),
    "selected": (),
    "rejected": (),
    "cancelled": (),
}
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
_DRIFT_LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_FORMAT = re.compile(r"[a-z0-9][a-z0-9_-]{0,15}")


def default_creative_attempts() -> dict[str, Any]:
    """Return an empty portable creative-attempt ledger."""

    return {
        "version": CREATIVE_ATTEMPTS_VERSION,
        "attempts": [],
        "updated_utc": "",
    }


def load_creative_attempts(project_path: Path) -> dict[str, Any]:
    """Load and validate the optional project-local creative ledger."""

    path = project_path / CREATIVE_ATTEMPTS_FILE
    if not path.exists():
        return default_creative_attempts()
    value = json.loads(path.read_text(encoding="utf-8"))
    return _normalize_ledger(value)


def create_creative_attempt(
    project_path: Path,
    *,
    shot_number: int,
    output_role: str,
    prompt: str,
    prompt_revision: int,
    reason: str,
    drift_labels: Sequence[str] = (),
    source_candidate_id: str = "",
    parent_attempt_id: str = "",
    reference_assets: Sequence[str] = (),
    character_ids: Sequence[str] = (),
    desired_output: Mapping[str, Any] | None = None,
    operator_target: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    notes: str = "",
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Freeze one creative revision and its provider-neutral handoff packet.

    ``attempt_number`` counts creative revisions within a lineage.  It never
    reads or modifies the execution ledger's technical attempt count.
    """

    shot = _positive_integer(shot_number, "shot_number")
    role = str(output_role or "").strip().lower()
    if role not in OUTPUT_ROLES:
        raise ValueError("output_role must be image or video.")
    prompt_text = _required_text(prompt, "prompt", 40_000)
    revision_number = _positive_integer(prompt_revision, "prompt_revision")
    retry_reason = _required_text(reason, "reason", 4_000)
    safe_drifts = _drift_labels(drift_labels)
    safe_source_id = _optional_id(source_candidate_id, "source_candidate_id")
    safe_parent_id = _optional_id(parent_attempt_id, "parent_attempt_id")
    safe_character_ids = _safe_id_list(character_ids, "character_ids")

    with project_lock(project_path):
        based_on_revision = assert_project_revision(project_path, expected_revision)
        _require_known_shot(project_path, shot)
        ledger = load_creative_attempts(project_path)
        manifest = load_asset_manifest(project_path)
        candidates = {
            str(item.get("candidate_id")): item
            for item in manifest.get("candidates", [])
            if isinstance(item, Mapping) and str(item.get("candidate_id") or "")
        }
        source_snapshot = _source_candidate_snapshot(
            project_path,
            candidates,
            safe_source_id,
            expected_shot=shot,
        )
        parent = _find_attempt(ledger, safe_parent_id) if safe_parent_id else None
        lineage = _build_lineage(
            project_path.name,
            ledger["attempts"],
            shot=shot,
            role=role,
            source_candidate_id=safe_source_id,
            source_snapshot=source_snapshot,
            parent=parent,
        )
        previous = _latest_lineage_attempt(ledger["attempts"], lineage["lineage_id"])
        if previous is not None and revision_number <= int(previous["prompt"]["revision"]):
            raise ValueError(
                "prompt_revision must increase within a creative lineage "
                f"(latest is {previous['prompt']['revision']})."
            )

        output = _normalize_desired_output(
            project_path,
            shot=shot,
            role=role,
            value=desired_output or {},
        )
        continuity = load_continuity_review(project_path)
        references = _reference_snapshot(
            project_path,
            continuity=continuity,
            candidates=candidates,
            shot=shot,
            requested_character_ids=safe_character_ids,
            explicit_paths=[*reference_assets, output.get("source_image", "")],
        )
        attempt_number = 1 + max(
            (
                int(item["attempt_number"])
                for item in ledger["attempts"]
                if item["lineage"]["lineage_id"] == lineage["lineage_id"]
            ),
            default=0,
        )
        created = _utc_stamp()
        attempt_id = _attempt_id(
            shot=shot,
            role=role,
            attempt_number=attempt_number,
            based_on_revision=based_on_revision,
            prompt=prompt_text,
            reference_fingerprint=references["fingerprint"],
        )
        relative_json = f"requests/pending/{attempt_id}.handoff.json"
        relative_markdown = f"requests/pending/{attempt_id}.handoff.md"
        attempt: dict[str, Any] = {
            "attempt_id": attempt_id,
            "attempt_kind": CREATIVE_ATTEMPT_KIND,
            "attempt_number": attempt_number,
            "project_slug": project_path.name,
            "shot_number": shot,
            "output_role": role,
            "status": "ready_for_operator",
            "lineage": lineage,
            "creative_review": {
                "reason": retry_reason,
                "drift_labels": safe_drifts,
                "notes": _safe_text(notes, "notes", 10_000),
            },
            "prompt": {
                "text": prompt_text,
                "revision": revision_number,
                "sha256": _sha256_bytes(prompt_text.encode("utf-8")),
            },
            "references": references,
            "desired_output": output,
            "operator_target": _normalize_operator_target(operator_target or {}),
            "settings": _sanitize(settings or {}),
            "result_candidate_ids": [],
            "selected_candidate_id": "",
            "external_request_id": "",
            "handoff": {
                "state": "pending",
                "json_path": relative_json,
                "markdown_path": relative_markdown,
            },
            "attempt_semantics": {
                "counts": "creative_prompt_or_reference_revisions_only",
                "technical_job_retries": (
                    "tracked_in_the_execution_ledger_and_never_increment_this_attempt_number"
                ),
            },
            "based_on_project_revision": based_on_revision,
            "created_utc": created,
            "updated_utc": created,
            "status_history": [
                {
                    "from": "",
                    "to": "ready_for_operator",
                    "note": "Creative revision packet created locally; no external action executed.",
                    "utc": created,
                }
            ],
        }
        attempt = _normalize_attempt(attempt)
        ledger["attempts"].append(attempt)
        ledger["updated_utc"] = created
        _write_ledger(project_path, ledger)
        _write_handoff(project_path, attempt)
        return {
            "attempt": copy.deepcopy(attempt),
            "revision": project_revision(project_path),
            "handoff_json": project_path / relative_json,
            "handoff_markdown": project_path / relative_markdown,
        }


# The long name makes the no-execution boundary explicit at integration sites.
create_creative_retry_handoff = create_creative_attempt


def transition_creative_attempt(
    attempt: Mapping[str, Any],
    to_status: str,
    *,
    note: str = "",
    result_candidate_ids: Sequence[str] = (),
    selected_candidate_id: str = "",
    external_request_id: str = "",
    transitioned_utc: str = "",
) -> dict[str, Any]:
    """Purely return the next creative state without mutating ``attempt``.

    Filesystem and manifest validation intentionally live in
    :func:`update_creative_attempt_status`; this function is deterministic and
    suitable for UI reducers, tests, and policy checks.
    """

    current = _normalize_attempt(attempt)
    target = str(to_status or "").strip()
    if target not in CREATIVE_STATUSES:
        raise ValueError("Unknown creative attempt status: " + target)
    source = current["status"]
    if target == source:
        return copy.deepcopy(current)
    if target not in _ALLOWED_TRANSITIONS[source]:
        raise ValueError(f"Invalid creative attempt transition: {source} -> {target}")

    safe_note = _safe_text(note, "note", 10_000)
    result_ids = _safe_id_list(result_candidate_ids, "result_candidate_ids")
    chosen = _optional_id(selected_candidate_id, "selected_candidate_id")
    request_id = _safe_text(external_request_id, "external_request_id", 1_000)
    if target == "candidates_imported" and not result_ids:
        raise ValueError("candidates_imported requires at least one result candidate ID.")
    if target == "selected":
        available = list(current["result_candidate_ids"])
        if result_ids:
            available = result_ids
        if not chosen or chosen not in available:
            raise ValueError("selected requires a selected candidate from the imported results.")
    if target in {"rejected", "cancelled"} and not safe_note:
        raise ValueError(f"{target} requires an audit note.")

    updated = copy.deepcopy(current)
    if result_ids:
        updated["result_candidate_ids"] = result_ids
    if chosen:
        updated["selected_candidate_id"] = chosen
    if request_id:
        updated["external_request_id"] = request_id
    stamp = _safe_text(transitioned_utc, "transitioned_utc", 100)
    if not stamp:
        raise ValueError("transitioned_utc is required for a pure status transition.")
    updated["status"] = target
    updated["updated_utc"] = stamp
    updated["status_history"].append(
        {"from": source, "to": target, "note": safe_note, "utc": stamp}
    )
    return _normalize_attempt(updated)


def update_creative_attempt_status(
    project_path: Path,
    attempt_id: str,
    to_status: str,
    *,
    note: str = "",
    result_candidate_ids: Sequence[str] = (),
    selected_candidate_id: str = "",
    external_request_id: str = "",
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Validate and durably apply one creative status transition."""

    safe_attempt_id = _required_id(attempt_id, "attempt_id")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        ledger = load_creative_attempts(project_path)
        index = next(
            (
                position
                for position, item in enumerate(ledger["attempts"])
                if item["attempt_id"] == safe_attempt_id
            ),
            None,
        )
        if index is None:
            raise ValueError(f"Unknown creative attempt: {safe_attempt_id}")
        current = ledger["attempts"][index]
        updated = transition_creative_attempt(
            current,
            to_status,
            note=note,
            result_candidate_ids=result_candidate_ids,
            selected_candidate_id=selected_candidate_id,
            external_request_id=external_request_id,
            transitioned_utc=_utc_stamp(),
        )
        _validate_result_candidates(project_path, updated)
        if updated["status"] in TERMINAL_CREATIVE_STATUSES:
            updated = _archive_handoff_fields(updated)
        ledger["attempts"][index] = updated
        ledger["updated_utc"] = updated["updated_utc"]
        _write_ledger(project_path, ledger)
        _write_handoff(project_path, updated)
        if updated["handoff"]["state"] == "completed":
            _remove_superseded_pending_handoff(project_path, updated["attempt_id"])
        return {
            "attempt": copy.deepcopy(updated),
            "revision": project_revision(project_path),
            "handoff_json": project_path / updated["handoff"]["json_path"],
            "handoff_markdown": project_path / updated["handoff"]["markdown_path"],
        }


def _normalize_ledger(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("creative_attempts.json must contain an object.")
    if value.get("version") != CREATIVE_ATTEMPTS_VERSION:
        raise ValueError(
            "Unsupported creative attempts version: " + str(value.get("version"))
        )
    raw_attempts = value.get("attempts")
    if not isinstance(raw_attempts, list):
        raise ValueError("creative_attempts.json attempts must be a list.")
    attempts = [_normalize_attempt(item) for item in raw_attempts]
    ids = [item["attempt_id"] for item in attempts]
    if len(ids) != len(set(ids)):
        raise ValueError("creative_attempts.json contains duplicate attempt IDs.")
    lineage_numbers: set[tuple[str, int]] = set()
    for item in attempts:
        key = (item["lineage"]["lineage_id"], item["attempt_number"])
        if key in lineage_numbers:
            raise ValueError("A creative lineage contains duplicate attempt numbers.")
        lineage_numbers.add(key)
    return {
        "version": CREATIVE_ATTEMPTS_VERSION,
        "attempts": attempts,
        "updated_utc": _safe_text(value.get("updated_utc", ""), "updated_utc", 100),
    }


def _normalize_attempt(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Each creative attempt must be an object.")
    result = copy.deepcopy(dict(value))
    result["attempt_id"] = _required_id(result.get("attempt_id", ""), "attempt_id")
    if result.get("attempt_kind") != CREATIVE_ATTEMPT_KIND:
        raise ValueError("Creative attempt has an invalid attempt_kind.")
    result["attempt_number"] = _positive_integer(
        result.get("attempt_number"), "attempt_number"
    )
    result["shot_number"] = _positive_integer(result.get("shot_number"), "shot_number")
    role = str(result.get("output_role") or "")
    if role not in OUTPUT_ROLES:
        raise ValueError("Creative attempt has an invalid output_role.")
    result["output_role"] = role
    status = str(result.get("status") or "")
    if status not in CREATIVE_STATUSES:
        raise ValueError("Creative attempt has an invalid status.")
    result["status"] = status
    lineage = result.get("lineage")
    if not isinstance(lineage, Mapping):
        raise ValueError("Creative attempt lineage must be an object.")
    result["lineage"] = copy.deepcopy(dict(lineage))
    result["lineage"]["lineage_id"] = _required_id(
        lineage.get("lineage_id", ""), "lineage_id"
    )
    result["lineage"]["parent_attempt_id"] = _optional_id(
        lineage.get("parent_attempt_id", ""), "parent_attempt_id"
    )
    result["lineage"]["root_candidate_id"] = _safe_text(
        lineage.get("root_candidate_id", ""), "root_candidate_id", 200
    )
    result["lineage"]["source_candidate_id"] = _optional_id(
        lineage.get("source_candidate_id", ""), "source_candidate_id"
    )
    result["lineage"]["candidate_ancestry"] = _safe_id_list(
        lineage.get("candidate_ancestry", []), "candidate_ancestry"
    )
    prompt = result.get("prompt")
    if not isinstance(prompt, Mapping):
        raise ValueError("Creative attempt prompt must be an object.")
    prompt_text = _required_text(prompt.get("text", ""), "prompt.text", 40_000)
    result["prompt"] = {
        "text": prompt_text,
        "revision": _positive_integer(prompt.get("revision"), "prompt.revision"),
        "sha256": str(prompt.get("sha256") or ""),
    }
    if result["prompt"]["sha256"] != _sha256_bytes(prompt_text.encode("utf-8")):
        raise ValueError("Creative attempt prompt hash does not match its text.")
    result["result_candidate_ids"] = _safe_id_list(
        result.get("result_candidate_ids", []), "result_candidate_ids"
    )
    result["selected_candidate_id"] = _optional_id(
        result.get("selected_candidate_id", ""), "selected_candidate_id"
    )
    if result["selected_candidate_id"] and result["selected_candidate_id"] not in result["result_candidate_ids"]:
        raise ValueError("Selected candidate is not one of the attempt results.")
    history = result.get("status_history")
    if not isinstance(history, list) or not history:
        raise ValueError("Creative attempt status_history must be a non-empty list.")
    result["status_history"] = copy.deepcopy(history)
    if str(history[-1].get("to") if isinstance(history[-1], Mapping) else "") != status:
        raise ValueError("Creative attempt status does not match its history.")
    handoff = result.get("handoff")
    if not isinstance(handoff, Mapping):
        raise ValueError("Creative attempt handoff must be an object.")
    state = str(handoff.get("state") or "")
    if state not in {"pending", "completed"}:
        raise ValueError("Creative attempt handoff state is invalid.")
    result["handoff"] = {
        "state": state,
        "json_path": _safe_relative_path(handoff.get("json_path", ""), "handoff.json_path"),
        "markdown_path": _safe_relative_path(
            handoff.get("markdown_path", ""), "handoff.markdown_path"
        ),
    }
    return result


def _build_lineage(
    project_slug: str,
    attempts: Sequence[Mapping[str, Any]],
    *,
    shot: int,
    role: str,
    source_candidate_id: str,
    source_snapshot: Mapping[str, Any] | None,
    parent: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if parent is not None:
        if int(parent["shot_number"]) != shot or parent["output_role"] != role:
            raise ValueError("Parent creative attempt belongs to another shot or output role.")
        parent_lineage = parent["lineage"]
        if source_candidate_id:
            allowed = {
                str(parent_lineage.get("source_candidate_id") or ""),
                *map(str, parent.get("result_candidate_ids", [])),
            }
            if source_candidate_id not in allowed:
                raise ValueError(
                    "source_candidate_id must be the parent's source or one of its imported results."
                )
        else:
            source_candidate_id = str(parent_lineage.get("source_candidate_id") or "")
            source_snapshot = copy.deepcopy(parent_lineage.get("source_candidate_snapshot"))
        ancestry = list(parent_lineage.get("candidate_ancestry", []))
        if source_candidate_id and source_candidate_id not in ancestry:
            ancestry.append(source_candidate_id)
        return {
            "lineage_id": parent_lineage["lineage_id"],
            "parent_attempt_id": parent["attempt_id"],
            "root_candidate_id": parent_lineage["root_candidate_id"],
            "source_candidate_id": source_candidate_id,
            "candidate_ancestry": ancestry,
            "source_candidate_snapshot": copy.deepcopy(source_snapshot) if source_snapshot else {},
        }

    root = source_candidate_id or f"planned-shot-{shot:03d}-{role}"
    lineage_id = "lineage-" + _sha256_bytes(
        f"{project_slug}|{shot}|{role}|{root}".encode("utf-8")
    )[:20]
    previous = _latest_lineage_attempt(attempts, lineage_id)
    ancestry = [source_candidate_id] if source_candidate_id else []
    parent_id = ""
    if previous is not None:
        parent_id = previous["attempt_id"]
        ancestry = list(previous["lineage"].get("candidate_ancestry", ancestry))
    return {
        "lineage_id": lineage_id,
        "parent_attempt_id": parent_id,
        "root_candidate_id": root,
        "source_candidate_id": source_candidate_id,
        "candidate_ancestry": ancestry,
        "source_candidate_snapshot": copy.deepcopy(source_snapshot) if source_snapshot else {},
    }


def _source_candidate_snapshot(
    project_path: Path,
    candidates: Mapping[str, Mapping[str, Any]],
    candidate_id: str,
    *,
    expected_shot: int,
) -> dict[str, Any] | None:
    if not candidate_id:
        return None
    candidate = candidates.get(candidate_id)
    if candidate is None:
        raise ValueError(f"Unknown source candidate: {candidate_id}")
    raw_shot = candidate.get("shot_number")
    if str(raw_shot or "").strip() != str(expected_shot):
        raise ValueError("Source candidate belongs to another shot.")
    path = _safe_relative_path(candidate.get("path", ""), "source candidate path")
    file_record = _file_record(project_path, path, scopes=("creative_source",))
    provenance = candidate.get("provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    return {
        "candidate_id": candidate_id,
        "asset_type": str(candidate.get("asset_type") or ""),
        "path": path,
        "sha256": file_record["sha256"],
        "bytes": file_record["bytes"],
        "status": str(candidate.get("status") or ""),
        "version": candidate.get("version", ""),
        "technical_provenance": {
            "job_id": str(provenance.get("job_id") or ""),
            "request_id": str(provenance.get("request_id") or ""),
            "attempt_number": provenance.get("attempt_number", ""),
            "input_hash": str(provenance.get("input_hash") or ""),
            "provider_id": str(provenance.get("provider_id") or ""),
            "model": str(provenance.get("model") or ""),
        },
    }


def _reference_snapshot(
    project_path: Path,
    *,
    continuity: Mapping[str, Any],
    candidates: Mapping[str, Mapping[str, Any]],
    shot: int,
    requested_character_ids: Sequence[str],
    explicit_paths: Sequence[object],
) -> dict[str, Any]:
    style = continuity["style_lock"]
    raw_character_locks = {
        item["character_id"]: item for item in continuity["character_locks"]
    }
    shot_review = next(
        (item for item in continuity["shot_reviews"] if item["shot_number"] == shot),
        None,
    )
    selected_character_ids = list(requested_character_ids)
    if not selected_character_ids and shot_review is not None:
        selected_character_ids = list(shot_review["character_ids"])
    if not selected_character_ids:
        selected_character_ids = [
            character_id
            for character_id, lock in raw_character_locks.items()
            if lock["locked"]
        ]

    locks: list[dict[str, Any]] = [
        {
            "scope": "style",
            "subject": "",
            "locked": bool(style["locked"]),
            "reference_candidate_ids": list(style["reference_candidate_ids"]),
            "reference_assets": list(style["reference_assets"]),
            "positive_prompt": str(style["positive_prompt"]),
            "negative_prompt": str(style["negative_prompt"]),
            "source_updated_utc": str(style["updated_utc"]),
        }
    ]
    for character_id in selected_character_ids:
        lock = raw_character_locks.get(character_id)
        if lock is None:
            locks.append(
                {
                    "scope": "character",
                    "subject": character_id,
                    "locked": False,
                    "reference_candidate_ids": [],
                    "reference_assets": [],
                    "identity_prompt": "",
                    "negative_prompt": "",
                    "source_updated_utc": "",
                }
            )
            continue
        locks.append(
            {
                "scope": "character",
                "subject": character_id,
                "locked": bool(lock["locked"]),
                "reference_candidate_ids": list(lock["reference_candidate_ids"]),
                "reference_assets": list(lock["reference_assets"]),
                "identity_prompt": str(lock["identity_prompt"]),
                "negative_prompt": str(lock["negative_prompt"]),
                "source_updated_utc": str(lock["updated_utc"]),
            }
        )

    records: dict[str, dict[str, Any]] = {}

    def add_path(raw_path: object, scope: str, candidate_id: str = "") -> None:
        text = str(raw_path or "").strip()
        if not text:
            return
        path = _safe_relative_path(text, "reference asset")
        record = records.get(path)
        if record is None:
            record = _file_record(project_path, path, scopes=(scope,))
            record["candidate_ids"] = []
            records[path] = record
        elif scope not in record["scopes"]:
            record["scopes"].append(scope)
        if candidate_id and candidate_id not in record["candidate_ids"]:
            record["candidate_ids"].append(candidate_id)

    for lock in locks:
        scope = lock["scope"] + (f":{lock['subject']}" if lock["subject"] else "")
        for candidate_id in lock["reference_candidate_ids"]:
            candidate = candidates.get(candidate_id)
            if candidate is None:
                raise ValueError(f"Locked reference candidate is unavailable: {candidate_id}")
            add_path(candidate.get("path", ""), scope, candidate_id)
        for path in lock["reference_assets"]:
            add_path(path, scope)
    for path in explicit_paths:
        add_path(path, "explicit")

    assets = [records[key] for key in sorted(records)]
    fingerprint_payload = {
        "locks": locks,
        "assets": [
            {
                "path": item["path"],
                "sha256": item["sha256"],
                "bytes": item["bytes"],
                "candidate_ids": item["candidate_ids"],
                "scopes": item["scopes"],
            }
            for item in assets
        ],
    }
    return {
        "locks": locks,
        "assets": assets,
        "all_scopes_locked": all(lock["locked"] for lock in locks),
        "all_assets_hashed": all(bool(item["sha256"]) for item in assets),
        "fingerprint": _canonical_hash(fingerprint_payload),
    }


def _normalize_desired_output(
    project_path: Path,
    *,
    shot: int,
    role: str,
    value: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("desired_output must be an object.")
    allowed = {
        "asset_type",
        "candidate_count",
        "formats",
        "aspect_ratio",
        "resolution",
        "duration_seconds",
        "include_audio",
        "source_image",
        "notes",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("Unknown desired_output fields: " + ", ".join(sorted(unknown)))
    expected_asset_type = "storyboard" if role == "image" else "video_clip"
    asset_type = str(value.get("asset_type") or expected_asset_type).strip()
    if asset_type != expected_asset_type:
        raise ValueError(f"{role} output must use asset_type {expected_asset_type}.")
    count = int(value.get("candidate_count") or 1)
    if not 1 <= count <= 20:
        raise ValueError("desired_output.candidate_count must be between 1 and 20.")
    raw_formats = value.get("formats") or (["png", "jpg", "webp"] if role == "image" else ["mp4", "mov", "webm"])
    if not isinstance(raw_formats, (list, tuple)) or isinstance(raw_formats, (str, bytes)):
        raise ValueError("desired_output.formats must be a list.")
    formats: list[str] = []
    for raw in raw_formats:
        item = str(raw or "").strip().lower().removeprefix(".")
        if not _FORMAT.fullmatch(item):
            raise ValueError(f"Invalid desired output format: {raw}")
        if item not in formats:
            formats.append(item)
    duration = value.get("duration_seconds")
    if role == "video":
        if duration in (None, ""):
            duration = _shot_duration(project_path, shot) or 5.0
        duration = float(duration)
        if not 0 < duration <= 60:
            raise ValueError("Video duration_seconds must be greater than 0 and at most 60.")
    else:
        if duration not in (None, "", 0, 0.0):
            raise ValueError("Image output cannot have a non-zero duration_seconds.")
        duration = 0.0
    source_image = _optional_relative_path(
        value.get("source_image", ""), "desired_output.source_image"
    )
    if role == "image" and source_image:
        raise ValueError("desired_output.source_image is only valid for video output.")
    return {
        "role": role,
        "asset_type": asset_type,
        "candidate_count": count,
        "formats": formats,
        "aspect_ratio": _safe_text(value.get("aspect_ratio", ""), "aspect_ratio", 40),
        "resolution": _safe_text(value.get("resolution", ""), "resolution", 80),
        "duration_seconds": duration,
        "include_audio": bool(value.get("include_audio", False)) if role == "video" else False,
        "source_image": source_image,
        "notes": _safe_text(value.get("notes", ""), "desired_output.notes", 4_000),
    }


def _normalize_operator_target(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("operator_target must be an object.")
    allowed = {"provider", "site", "model", "url", "paid"}
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("Unknown operator_target fields: " + ", ".join(sorted(unknown)))
    return _sanitize(
        {
            "provider": _safe_text(value.get("provider", ""), "provider", 200),
            "site": _safe_text(value.get("site", ""), "site", 200),
            "model": _safe_text(value.get("model", ""), "model", 200),
            "url": _safe_text(value.get("url", ""), "url", 2_000),
            "paid": bool(value.get("paid", False)),
        }
    )


def _validate_result_candidates(project_path: Path, attempt: Mapping[str, Any]) -> None:
    result_ids = list(attempt["result_candidate_ids"])
    if not result_ids:
        return
    candidates = {
        str(item.get("candidate_id")): item
        for item in load_asset_manifest(project_path).get("candidates", [])
        if isinstance(item, Mapping) and str(item.get("candidate_id") or "")
    }
    expected_type = attempt["desired_output"]["asset_type"]
    for candidate_id in result_ids:
        candidate = candidates.get(candidate_id)
        if candidate is None:
            raise ValueError(f"Unknown result candidate: {candidate_id}")
        if str(candidate.get("shot_number") or "") != str(attempt["shot_number"]):
            raise ValueError(f"Result candidate {candidate_id} belongs to another shot.")
        if candidate.get("asset_type") != expected_type:
            raise ValueError(
                f"Result candidate {candidate_id} is not a {expected_type} asset."
            )


def _archive_handoff_fields(attempt: Mapping[str, Any]) -> dict[str, Any]:
    updated = copy.deepcopy(dict(attempt))
    attempt_id = updated["attempt_id"]
    updated["handoff"] = {
        "state": "completed",
        "json_path": f"requests/completed/{attempt_id}.handoff.json",
        "markdown_path": f"requests/completed/{attempt_id}.handoff.md",
    }
    return _normalize_attempt(updated)


def _write_ledger(project_path: Path, ledger: Mapping[str, Any]) -> Path:
    normalized = _normalize_ledger(ledger)
    path = project_path / CREATIVE_ATTEMPTS_FILE
    atomic_write_text(path, json.dumps(_sanitize(normalized), ensure_ascii=False, indent=2) + "\n")
    return path


def _write_handoff(project_path: Path, attempt: Mapping[str, Any]) -> None:
    packet = _handoff_payload(attempt)
    json_path = project_path / attempt["handoff"]["json_path"]
    markdown_path = project_path / attempt["handoff"]["markdown_path"]
    atomic_write_text(json_path, json.dumps(packet, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(markdown_path, _handoff_markdown(packet))


def _handoff_payload(attempt: Mapping[str, Any]) -> dict[str, Any]:
    target = attempt["operator_target"]
    references = attempt["references"]
    paid = bool(target.get("paid", False))
    return _sanitize(
        {
            "handoff_version": CREATIVE_HANDOFF_VERSION,
            "handoff_kind": "creative_generation_operator_packet",
            "attempt_id": attempt["attempt_id"],
            "attempt_kind": attempt["attempt_kind"],
            "attempt_number": attempt["attempt_number"],
            "project_slug": attempt["project_slug"],
            "shot_number": attempt["shot_number"],
            "output_role": attempt["output_role"],
            "status": attempt["status"],
            "lineage": attempt["lineage"],
            "creative_review": attempt["creative_review"],
            "prompt": attempt["prompt"],
            "references": references,
            "desired_output": attempt["desired_output"],
            "operator_target": target,
            "settings": attempt["settings"],
            "result_candidate_ids": attempt["result_candidate_ids"],
            "selected_candidate_id": attempt["selected_candidate_id"],
            "external_request_id": attempt["external_request_id"],
            "based_on_project_revision": attempt["based_on_project_revision"],
            "execution_policy": {
                "external_execution_performed": False,
                "packet_only": True,
                "technical_retry_changes_creative_attempt_number": False,
                "operator_must_submit_and_download_results": True,
            },
            "checkpoints": {
                "prompt_revision_frozen": True,
                "reference_snapshot_frozen": True,
                "all_referenced_assets_hashed": references["all_assets_hashed"],
                "all_continuity_scopes_locked": references["all_scopes_locked"],
                "provider_model_selected": bool(target.get("provider") and target.get("model")),
                "terms_and_pricing_reviewed": False,
                "exact_destination_upload_rights_confirmed": False,
                "paid_submission_approved": not paid,
                "submitted": attempt["status"] not in {"ready_for_operator", "cancelled"},
                "originals_imported": bool(attempt["result_candidate_ids"]),
                "creative_review_complete": attempt["status"] in {"selected", "rejected"},
            },
            "created_utc": attempt["created_utc"],
            "updated_utc": attempt["updated_utc"],
        }
    )


def _handoff_markdown(packet: Mapping[str, Any]) -> str:
    target = packet["operator_target"]
    desired = packet["desired_output"]
    reference_lines = "\n".join(
        f"- `{item['path']}` - SHA-256 `{item['sha256']}` ({item['bytes']} bytes)"
        for item in packet["references"]["assets"]
    ) or "- No reference files are part of this revision."
    lock_lines = "\n".join(
        f"- [{'x' if item['locked'] else ' '}] {item['scope']}"
        + (f" `{item['subject']}`" if item["subject"] else "")
        for item in packet["references"]["locks"]
    )
    checkpoint_lines = "\n".join(
        f"- [{'x' if done else ' '}] {label.replace('_', ' ').title()}"
        for label, done in packet["checkpoints"].items()
    )
    formats = ", ".join(desired["formats"])
    return (
        f"# MythoFrame Creative Handoff: {packet['attempt_id']}\n\n"
        f"- Creative attempt: {packet['attempt_number']}\n"
        f"- Shot: {packet['shot_number']}\n"
        f"- Desired output: {desired['asset_type']} ({formats})\n"
        f"- Candidate count: {desired['candidate_count']}\n"
        f"- Suggested target: {target['provider']} / {target['model']}\n"
        f"- Status: {packet['status']}\n\n"
        "## Creative retry, not a technical retry\n\n"
        "This attempt number changes only when the prompt, references, or creative direction "
        "changes. Replaying a failed submission/download belongs in the execution ledger and "
        "must reuse this exact packet without creating another creative attempt.\n\n"
        "## Reason and drift\n\n"
        f"{packet['creative_review']['reason']}\n\n"
        f"Drift labels: {', '.join(packet['creative_review']['drift_labels']) or 'none'}\n\n"
        "## Prompt (frozen)\n\n"
        f"Revision {packet['prompt']['revision']}; SHA-256 `{packet['prompt']['sha256']}`\n\n"
        f"{packet['prompt']['text']}\n\n"
        "## Continuity locks\n\n"
        f"{lock_lines}\n\n"
        "## Exact reference snapshot\n\n"
        f"Fingerprint: `{packet['references']['fingerprint']}`\n\n"
        f"{reference_lines}\n\n"
        "## Hard stops before external action\n\n"
        f"{checkpoint_lines}\n\n"
        "This local packet does not authorize login, upload, submission, or payment. Confirm "
        "the exact destination's terms, privacy, pricing, and upload rights before acting.\n\n"
        "## Operator sequence\n\n"
        "1. Verify the prompt revision and every reference hash above.\n"
        "2. Choose a provider/model and review current terms, privacy, and pricing.\n"
        "3. Confirm rights for the exact destination before uploading any listed file.\n"
        "4. Obtain separate approval before any paid submission.\n"
        "5. Submit the frozen prompt/settings, then record the external request ID.\n"
        "6. Download original results and import them as candidates for this shot.\n"
        "7. Record continuity review and select or reject the imported candidates.\n"
    )


def _remove_superseded_pending_handoff(project_path: Path, attempt_id: str) -> None:
    pending = project_path / "requests" / "pending"
    completed = project_path / "requests" / "completed"
    completed.mkdir(parents=True, exist_ok=True)
    for suffix in ("handoff.json", "handoff.md"):
        old = pending / f"{attempt_id}.{suffix}"
        if old.exists():
            old.unlink()


def _find_attempt(ledger: Mapping[str, Any], attempt_id: str) -> dict[str, Any]:
    attempt = next(
        (item for item in ledger["attempts"] if item["attempt_id"] == attempt_id),
        None,
    )
    if attempt is None:
        raise ValueError(f"Unknown parent creative attempt: {attempt_id}")
    return attempt


def _latest_lineage_attempt(
    attempts: Sequence[Mapping[str, Any]], lineage_id: str
) -> Mapping[str, Any] | None:
    matching = [item for item in attempts if item["lineage"]["lineage_id"] == lineage_id]
    return max(matching, key=lambda item: int(item["attempt_number"]), default=None)


def _attempt_id(
    *,
    shot: int,
    role: str,
    attempt_number: int,
    based_on_revision: str,
    prompt: str,
    reference_fingerprint: str,
) -> str:
    digest = _sha256_bytes(
        f"{based_on_revision}|{prompt}|{reference_fingerprint}|{attempt_number}".encode("utf-8")
    )[:12]
    return f"creative-{shot:03d}-{role}-{attempt_number:03d}-{digest}"


def _file_record(project_path: Path, relative: str, *, scopes: Sequence[str]) -> dict[str, Any]:
    target = _project_file(project_path, relative)
    if not target.is_file():
        raise FileNotFoundError(f"Reference asset does not exist: {relative}")
    return {
        "path": relative,
        "sha256": _sha256_file(target),
        "bytes": target.stat().st_size,
        "scopes": list(scopes),
    }


def _project_file(project_path: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    target = (project_path / Path(*path.parts)).resolve()
    try:
        target.relative_to(project_path.resolve())
    except ValueError as exc:
        raise ValueError(f"Project-relative path escapes the project: {relative}") from exc
    return target


def _require_known_shot(project_path: Path, shot: int) -> None:
    path = project_path / "shot_table.csv"
    if not path.exists():
        raise FileNotFoundError(f"Missing canonical shot table: {path}")
    with path.open("r", encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    known = {
        int(str(row.get("shot_number") or "0"))
        for row in rows
        if str(row.get("shot_number") or "").strip().isdigit()
    }
    if shot not in known:
        raise ValueError(f"Unknown shot number: {shot}")


def _shot_duration(project_path: Path, shot: int) -> float:
    path = project_path / "shot_table.csv"
    if not path.exists():
        return 0.0
    with path.open("r", encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            if str(row.get("shot_number") or "").strip() != str(shot):
                continue
            text = str(row.get("duration") or "").strip().lower().removesuffix("s")
            try:
                return float(text)
            except ValueError:
                return 0.0
    return 0.0


def _safe_relative_path(value: object, field: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    path = PurePosixPath(text)
    if not text or path.is_absolute() or "." in path.parts or ".." in path.parts:
        raise ValueError(f"{field} must be a safe project-relative path.")
    return path.as_posix()


def _optional_relative_path(value: object, field: str) -> str:
    text = str(value or "").strip()
    return "" if not text else _safe_relative_path(text, field)


def _safe_id_list(value: object, field: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ValueError(f"{field} must be a list.")
    result: list[str] = []
    for raw in value:
        item = _required_id(raw, field)
        if item not in result:
            result.append(item)
    return result


def _drift_labels(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ValueError("drift_labels must be a list.")
    labels: list[str] = []
    for raw in value:
        label = str(raw or "").strip().lower()
        if not _DRIFT_LABEL.fullmatch(label):
            raise ValueError(f"Invalid drift label: {raw}")
        if label not in labels:
            labels.append(label)
    return labels


def _required_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not _SAFE_ID.fullmatch(text):
        raise ValueError(f"{field} must be a safe identifier.")
    return text


def _optional_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    return "" if not text else _required_id(text, field)


def _positive_integer(value: object, field: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive integer.") from exc
    if number < 1:
        raise ValueError(f"{field} must be a positive integer.")
    return number


def _required_text(value: object, field: str, limit: int) -> str:
    text = _safe_text(value, field, limit)
    if not text:
        raise ValueError(f"{field} is required.")
    return text


def _safe_text(value: object, field: str, limit: int) -> str:
    text = redact_log_text(str(value or "").strip())
    if len(text) > limit:
        raise ValueError(f"{field} exceeds {limit} characters.")
    return text


def _sanitize(value: Any) -> Any:
    value = redact_value(value)
    if isinstance(value, Mapping):
        return {str(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return redact_log_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_log_text(str(value))


def _canonical_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(payload.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
