"""Project-local continuity locks and candidate review annotations.

This module deliberately keeps existing canonical ownership intact:

* shot negative prompts remain in ``image_prompts.csv``;
* candidate selection and disposition remain in ``asset_manifest.json``;
* this file stores only continuity locks, review annotations, and policy.

No execution state or credentials belong here.  All mutations take the project
lock, use atomic sibling writes, and optionally enforce an optimistic revision.
The readiness function is pure so application and UI layers can share exactly
the same review gate without creating another store of creative truth.
"""

from __future__ import annotations

import copy
import csv
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from mythoframe.media import load_asset_manifest, same_asset_slot, set_asset_status
from mythoframe.provider_runtime import redact_log_text
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)


CONTINUITY_REVIEW_FILE = "continuity_review.json"
CONTINUITY_REVIEW_VERSION = 1
SIBLING_SELECTION_POLICIES = ("keep_generated", "needs_review", "rejected")
CANDIDATE_REVIEW_STATUSES = ("generated", "selected", "needs_review", "rejected")
DRIFT_LABEL_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SAFE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")


def default_continuity_review() -> dict[str, Any]:
    """Return a fresh continuity model with no implicit creative decisions."""

    return {
        "version": CONTINUITY_REVIEW_VERSION,
        "sibling_selection_policy": "keep_generated",
        "style_lock": _empty_reference_lock(),
        "character_locks": [],
        "shot_reviews": [],
        "updated_utc": "",
    }


def load_continuity_review(project_path: Path) -> dict[str, Any]:
    """Load and normalize the optional project-local continuity model."""

    path = project_path / CONTINUITY_REVIEW_FILE
    if not path.exists():
        return default_continuity_review()
    value = json.loads(path.read_text(encoding="utf-8"))
    return _normalize_model(value, project_path=project_path)


def save_continuity_review(
    project_path: Path,
    model: Mapping[str, Any],
    *,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Validate and persist a complete model without silently changing locks.

    A locked reference set must first be explicitly unlocked with
    :func:`unlock_reference_lock`; this prevents a bulk editor from replacing a
    continuity anchor by accident.
    """

    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        current = load_continuity_review(project_path)
        normalized = _normalize_model(model, project_path=project_path)
        _validate_character_references(project_path, normalized)
        _assert_locked_references_preserved(current, normalized)
        return _persist(project_path, normalized)


def set_sibling_selection_policy(
    project_path: Path,
    policy: str,
    *,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Choose what happens to unselected candidates in the same asset slot."""

    normalized_policy = str(policy or "").strip()
    if normalized_policy not in SIBLING_SELECTION_POLICIES:
        raise ValueError(
            "sibling selection policy must be one of: "
            + ", ".join(SIBLING_SELECTION_POLICIES)
        )
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_continuity_review(project_path)
        model["sibling_selection_policy"] = normalized_policy
        return _persist(project_path, model)


def set_style_reference_lock(
    project_path: Path,
    *,
    reference_candidate_ids: Sequence[str] = (),
    reference_assets: Sequence[str] = (),
    positive_prompt: str = "",
    negative_prompt: str = "",
    notes: str = "",
    locked: bool = True,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Create or update the project-wide style continuity anchor."""

    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_continuity_review(project_path)
        proposed = _normalize_reference_lock(
            {
                "locked": locked,
                "reference_candidate_ids": list(reference_candidate_ids),
                "reference_assets": list(reference_assets),
                "positive_prompt": positive_prompt,
                "negative_prompt": negative_prompt,
                "notes": notes,
                "updated_utc": _utc_stamp(),
            },
            project_path=project_path,
            label="style_lock",
        )
        _assert_reference_can_change(model["style_lock"], proposed, "style")
        model["style_lock"] = proposed
        return _persist(project_path, model)


def set_character_reference_lock(
    project_path: Path,
    character_id: str,
    *,
    reference_candidate_ids: Sequence[str] = (),
    reference_assets: Sequence[str] = (),
    identity_prompt: str = "",
    negative_prompt: str = "",
    notes: str = "",
    locked: bool = True,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Create or update one character's portable identity/reference lock."""

    safe_character_id = _safe_id(character_id, "character_id")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        _require_known_characters(project_path, (safe_character_id,))
        model = load_continuity_review(project_path)
        proposed = _normalize_character_lock(
            {
                "character_id": safe_character_id,
                "locked": locked,
                "reference_candidate_ids": list(reference_candidate_ids),
                "reference_assets": list(reference_assets),
                "identity_prompt": identity_prompt,
                "negative_prompt": negative_prompt,
                "notes": notes,
                "updated_utc": _utc_stamp(),
            },
            project_path=project_path,
        )
        locks = {
            item["character_id"]: item for item in model["character_locks"]
        }
        current = locks.get(safe_character_id)
        if current is not None:
            _assert_reference_can_change(current, proposed, f"character {safe_character_id}")
        locks[safe_character_id] = proposed
        model["character_locks"] = [locks[key] for key in sorted(locks)]
        return _persist(project_path, model)


def unlock_reference_lock(
    project_path: Path,
    kind: str,
    *,
    character_id: str = "",
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Explicitly unlock a style or character anchor before replacing it."""

    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind not in {"style", "character"}:
        raise ValueError("Reference lock kind must be style or character.")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        model = load_continuity_review(project_path)
        if normalized_kind == "style":
            model["style_lock"]["locked"] = False
            model["style_lock"]["updated_utc"] = _utc_stamp()
        else:
            safe_character_id = _safe_id(character_id, "character_id")
            target = next(
                (
                    item
                    for item in model["character_locks"]
                    if item["character_id"] == safe_character_id
                ),
                None,
            )
            if target is None:
                raise ValueError(f"Unknown character reference lock: {safe_character_id}")
            target["locked"] = False
            target["updated_utc"] = _utc_stamp()
        return _persist(project_path, model)


def set_shot_continuity_review(
    project_path: Path,
    shot_number: int,
    *,
    character_ids: Sequence[str] = (),
    drift_labels: Sequence[str] = (),
    retry_reason: str = "",
    notes: str = "",
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Record shot-specific continuity requirements and unresolved drift."""

    shot = _positive_integer(shot_number, "shot_number")
    safe_character_ids = _safe_id_list(character_ids, "character_ids")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        _require_known_characters(project_path, safe_character_ids)
        model = load_continuity_review(project_path)
        reviews = {item["shot_number"]: item for item in model["shot_reviews"]}
        current = reviews.get(shot, _empty_shot_review(shot))
        current.update(
            {
                "character_ids": safe_character_ids,
                "drift_labels": _drift_labels(drift_labels),
                "retry_reason": _safe_text(retry_reason, "retry_reason", 4000),
                "notes": _safe_text(notes, "notes", 10_000),
                "updated_utc": _utc_stamp(),
            }
        )
        reviews[shot] = _normalize_shot_review(current)
        model["shot_reviews"] = [reviews[key] for key in sorted(reviews)]
        return _persist(project_path, model)


def set_shot_negative_prompt(
    project_path: Path,
    shot_number: int,
    negative_prompt: str,
    *,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Update the existing canonical image-prompt rows for one shot."""

    shot = _positive_integer(shot_number, "shot_number")
    prompt = _safe_text(negative_prompt, "negative_prompt", 20_000)
    path = project_path / "image_prompts.csv"
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        if not path.exists():
            raise FileNotFoundError(f"Missing canonical image prompts: {path}")
        with path.open("r", encoding="utf-8", newline="") as file:
            reader = csv.DictReader(file)
            fieldnames = list(reader.fieldnames or ())
            rows = [dict(row) for row in reader]
        if "negative_prompt" not in fieldnames:
            raise ValueError("image_prompts.csv is missing the negative_prompt column.")
        changed = 0
        for row in rows:
            if str(row.get("shot_number") or "").strip() == str(shot):
                row["negative_prompt"] = prompt
                changed += 1
        if not changed:
            raise ValueError(f"image_prompts.csv has no row for shot {shot}.")
        buffer = StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        atomic_write_text(path, buffer.getvalue(), newline="")
        return {
            "shot_number": shot,
            "updated_rows": changed,
            "negative_prompt": prompt,
            "revision": project_revision(project_path),
        }


def record_candidate_review(
    project_path: Path,
    candidate_id: str,
    *,
    status: str | None = None,
    drift_labels: Sequence[str] = (),
    retry_reason: str = "",
    notes: str = "",
    reviewed: bool = True,
    motion_reviewed: bool = False,
    motion_issues: Sequence[str] = (),
    motion_notes: str = "",
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Persist review annotations while leaving disposition in the manifest.

    Passing ``status='selected'`` applies the configured sibling policy.  Other
    statuses update only the manifest candidate named by ``candidate_id``.
    """

    safe_candidate_id = _safe_id(candidate_id, "candidate_id")
    normalized_status = None if status is None else str(status).strip()
    if normalized_status is not None and normalized_status not in CANDIDATE_REVIEW_STATUSES:
        raise ValueError(
            "candidate review status must be one of: "
            + ", ".join(CANDIDATE_REVIEW_STATUSES)
        )
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        manifest = load_asset_manifest(project_path)
        candidate = next(
            (
                item
                for item in manifest.get("candidates", [])
                if isinstance(item, Mapping) and item.get("candidate_id") == safe_candidate_id
            ),
            None,
        )
        if candidate is None:
            raise ValueError(f"Unknown asset candidate: {safe_candidate_id}")
        shot = _candidate_shot(candidate)
        if shot is None:
            raise ValueError("Candidate review requires a shot-scoped asset.")

        model = load_continuity_review(project_path)
        policy_siblings: list[Mapping[str, Any]] = []
        if normalized_status is not None:
            sibling_status = _manifest_sibling_status(model["sibling_selection_policy"])
            if normalized_status == "selected" and model["sibling_selection_policy"] != "keep_generated":
                policy_siblings = [
                    item
                    for item in manifest.get("candidates", [])
                    if isinstance(item, dict)
                    and item.get("candidate_id") != safe_candidate_id
                    and same_asset_slot(item, candidate)
                ]
            set_asset_status(
                project_path,
                safe_candidate_id,
                status=normalized_status,
                sibling_status=sibling_status,
            )

        reviews = {item["shot_number"]: item for item in model["shot_reviews"]}
        shot_review = reviews.get(shot, _empty_shot_review(shot))
        annotations = {
            item["candidate_id"]: item for item in shot_review["candidate_reviews"]
        }
        annotations[safe_candidate_id] = _normalize_candidate_annotation(
            {
                "candidate_id": safe_candidate_id,
                "reviewed": reviewed,
                "drift_labels": list(drift_labels),
                "retry_reason": retry_reason,
                "notes": notes,
                "motion_reviewed": motion_reviewed,
                "motion_issues": list(motion_issues),
                "motion_notes": motion_notes,
                "reviewed_utc": _utc_stamp(),
            }
        )
        for sibling in policy_siblings:
            sibling_id = str(sibling.get("candidate_id") or "").strip()
            if not sibling_id:
                continue
            policy = model["sibling_selection_policy"]
            reason = (
                f"Sibling policy {policy} applied after selecting {safe_candidate_id}."
            )
            annotations[sibling_id] = _normalize_candidate_annotation(
                {
                    "candidate_id": sibling_id,
                    "reviewed": False,
                    "drift_labels": [],
                    "retry_reason": reason,
                    "notes": "Automatic sibling disposition; no continuity approval recorded.",
                    "motion_reviewed": False,
                    "motion_issues": [],
                    "motion_notes": "",
                    "reviewed_utc": _utc_stamp(),
                }
            )
        shot_review["candidate_reviews"] = [
            annotations[key] for key in sorted(annotations)
        ]
        shot_review["updated_utc"] = _utc_stamp()
        reviews[shot] = _normalize_shot_review(shot_review)
        model["shot_reviews"] = [reviews[key] for key in sorted(reviews)]
        persisted = _persist(project_path, model)
        return {
            "candidate_id": safe_candidate_id,
            "shot_number": shot,
            "status": normalized_status or str(candidate.get("status") or ""),
            "annotation": copy.deepcopy(annotations[safe_candidate_id]),
            "sibling_selection_policy": persisted["sibling_selection_policy"],
            "revision": project_revision(project_path),
        }


def select_candidate_with_policy(
    project_path: Path,
    candidate_id: str,
    *,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Select one candidate and apply the project-local sibling disposition."""

    return record_candidate_review(
        project_path,
        candidate_id,
        status="selected",
        reviewed=False,
        expected_revision=expected_revision,
    )


def shot_review_blockers(
    model: Mapping[str, Any],
    asset_manifest: Mapping[str, Any],
    image_prompt_rows: Sequence[Mapping[str, Any]],
    shot_number: int,
    *,
    characters: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return pure, deterministic continuity/review blockers for one shot."""

    shot = _positive_integer(shot_number, "shot_number")
    normalized = _normalize_model(model, project_path=None)
    if not isinstance(asset_manifest, Mapping):
        raise ValueError("Asset manifest must be an object.")
    raw_candidates = asset_manifest.get("candidates", [])
    if not isinstance(raw_candidates, list):
        raise ValueError("Asset manifest candidates must be a list.")
    candidates = [item for item in raw_candidates if isinstance(item, Mapping)]
    rows = [item for item in image_prompt_rows if isinstance(item, Mapping)]
    blockers: list[dict[str, str]] = []

    candidates_by_id = {
        str(item.get("candidate_id") or "").strip(): item for item in candidates
    }
    candidates_by_path = {
        str(item.get("path") or "").strip(): item for item in candidates
    }
    style_lock = normalized["style_lock"]
    blockers.extend(
        _reference_lock_blockers(
            style_lock,
            scope="style",
            candidates_by_id=candidates_by_id,
            candidates_by_path=candidates_by_path,
        )
    )

    shot_review = next(
        (item for item in normalized["shot_reviews"] if item["shot_number"] == shot),
        None,
    )
    if shot_review is None:
        blockers.append(_blocker("continuity", "shot_review_missing", "Create the shot continuity review."))
        shot_review = _empty_shot_review(shot)

    character_locks = {
        item["character_id"]: item for item in normalized["character_locks"]
    }
    known_character_ids = (
        None
        if characters is None
        else {
            str(item.get("id") or "").strip()
            for item in characters
            if isinstance(item, Mapping) and str(item.get("id") or "").strip()
        }
    )
    for character_id in shot_review["character_ids"]:
        if known_character_ids is not None and character_id not in known_character_ids:
            blockers.append(
                _blocker(
                    "continuity",
                    "character_definition_missing",
                    f"Character {character_id} is not present in characters.json.",
                    subject=character_id,
                )
            )
        lock = character_locks.get(character_id)
        if lock is None:
            blockers.append(
                _blocker(
                    "continuity",
                    "character_lock_missing",
                    f"Lock references for character {character_id}.",
                    subject=character_id,
                )
            )
            continue
        blockers.extend(
            _reference_lock_blockers(
                lock,
                scope="character",
                candidates_by_id=candidates_by_id,
                candidates_by_path=candidates_by_path,
                subject=character_id,
            )
        )

    shot_rows = [
        row
        for row in rows
        if str(row.get("shot_number") or "").strip() == str(shot)
    ]
    if not shot_rows:
        blockers.append(
            _blocker("prompt", "image_prompt_row_missing", "Add an image prompt row for this shot.")
        )
    else:
        missing_negative = [
            str(row.get("candidate_id") or f"row-{index}")
            for index, row in enumerate(shot_rows, start=1)
            if not str(row.get("negative_prompt") or "").strip()
        ]
        if missing_negative:
            blockers.append(
                _blocker(
                    "prompt",
                    "negative_prompt_missing",
                    "Add a negative prompt for: " + ", ".join(missing_negative) + ".",
                )
            )

    if shot_review["drift_labels"]:
        blockers.append(
            _blocker(
                "continuity",
                "shot_drift_unresolved",
                "Resolve shot drift: " + ", ".join(shot_review["drift_labels"]) + ".",
            )
        )
        if not shot_review["retry_reason"]:
            blockers.append(
                _blocker(
                    "continuity",
                    "shot_retry_reason_missing",
                    "Record why this shot needs another generation attempt.",
                )
            )

    shot_candidates = [item for item in candidates if _candidate_shot(item) == shot]
    annotations = {
        item["candidate_id"]: item for item in shot_review["candidate_reviews"]
    }
    selected_by_type: dict[str, list[Mapping[str, Any]]] = {
        asset_type: [
            item
            for item in shot_candidates
            if item.get("asset_type") == asset_type and item.get("status") == "selected"
        ]
        for asset_type in ("storyboard", "video_clip")
    }
    for asset_type, selected in selected_by_type.items():
        if len(selected) != 1:
            blockers.append(
                _blocker(
                    "candidate",
                    f"selected_{asset_type}_required",
                    f"Select exactly one {asset_type} candidate; found {len(selected)}.",
                )
            )
        for candidate in selected:
            candidate_id = str(candidate.get("candidate_id") or "").strip()
            annotation = annotations.get(candidate_id)
            if annotation is None or not annotation["reviewed"]:
                blockers.append(
                    _blocker(
                        "candidate",
                        "selected_candidate_review_missing",
                        f"Record an explicit no-drift review for selected candidate {candidate_id}.",
                        subject=candidate_id,
                    )
                )
            elif annotation["drift_labels"]:
                blockers.append(
                    _blocker(
                        "candidate",
                        "selected_candidate_drift",
                        f"Resolve drift on {candidate_id}: "
                        + ", ".join(annotation["drift_labels"])
                        + ".",
                        subject=candidate_id,
                    )
                )
            if asset_type == "video_clip":
                if annotation is None or not annotation["motion_reviewed"]:
                    blockers.append(
                        _blocker(
                            "motion",
                            "motion_review_missing",
                            f"Review motion clarity and unwanted movement for selected clip {candidate_id}.",
                            subject=candidate_id,
                        )
                    )
                elif annotation["motion_issues"]:
                    blockers.append(
                        _blocker(
                            "motion",
                            "motion_issues_unresolved",
                            f"Resolve motion issues on {candidate_id}: "
                            + ", ".join(annotation["motion_issues"])
                            + ".",
                            subject=candidate_id,
                        )
                    )

    for candidate in shot_candidates:
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        status = str(candidate.get("status") or "").strip()
        annotation = annotations.get(candidate_id)
        if status == "needs_review":
            blockers.append(
                _blocker(
                    "candidate",
                    "candidate_needs_review",
                    f"Resolve candidate {candidate_id} before the shot can pass.",
                    subject=candidate_id,
                )
            )
            if annotation is None or not annotation["retry_reason"]:
                blockers.append(
                    _blocker(
                        "candidate",
                        "candidate_retry_reason_missing",
                        f"Record a retry/review reason for {candidate_id}.",
                        subject=candidate_id,
                    )
                )
        elif status == "rejected" and annotation is not None and not annotation["retry_reason"]:
            blockers.append(
                _blocker(
                    "candidate",
                    "candidate_retry_reason_missing",
                    f"Record the rejection or retry reason for {candidate_id}.",
                    subject=candidate_id,
                )
            )

    for candidate_id in sorted(annotations):
        candidate = next(
            (
                item
                for item in candidates
                if str(item.get("candidate_id") or "").strip() == candidate_id
            ),
            None,
        )
        if candidate is None or _candidate_shot(candidate) != shot:
            blockers.append(
                _blocker(
                    "candidate",
                    "candidate_review_orphaned",
                    f"Review annotation points to unavailable candidate {candidate_id}.",
                    subject=candidate_id,
                )
            )

    return {
        "shot_number": shot,
        "ready": not blockers,
        "sibling_selection_policy": normalized["sibling_selection_policy"],
        "blockers": blockers,
    }


def _persist(project_path: Path, model: Mapping[str, Any]) -> dict[str, Any]:
    normalized = _normalize_model(model, project_path=project_path)
    normalized["updated_utc"] = _utc_stamp()
    atomic_write_text(
        project_path / CONTINUITY_REVIEW_FILE,
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
    )
    return copy.deepcopy(normalized)


def _normalize_model(
    value: Mapping[str, Any] | object,
    *,
    project_path: Path | None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Continuity review must be an object.")
    _reject_unknown(
        value,
        {
            "version",
            "sibling_selection_policy",
            "style_lock",
            "character_locks",
            "shot_reviews",
            "updated_utc",
        },
        "continuity_review",
    )
    version = value.get("version", CONTINUITY_REVIEW_VERSION)
    if version != CONTINUITY_REVIEW_VERSION:
        raise ValueError(f"Unsupported continuity review version: {version}")
    policy = str(value.get("sibling_selection_policy") or "keep_generated").strip()
    if policy not in SIBLING_SELECTION_POLICIES:
        raise ValueError("Unsupported sibling selection policy: " + policy)
    style = _normalize_reference_lock(
        value.get("style_lock", {}),
        project_path=project_path,
        label="style_lock",
    )
    raw_character_locks = value.get("character_locks", [])
    if not isinstance(raw_character_locks, list):
        raise ValueError("character_locks must be a list.")
    character_locks = [
        _normalize_character_lock(item, project_path=project_path)
        for item in raw_character_locks
    ]
    character_ids = [item["character_id"] for item in character_locks]
    if len(set(character_ids)) != len(character_ids):
        raise ValueError("character_locks contains duplicate character_id values.")
    raw_shots = value.get("shot_reviews", [])
    if not isinstance(raw_shots, list):
        raise ValueError("shot_reviews must be a list.")
    shots = [_normalize_shot_review(item) for item in raw_shots]
    shot_numbers = [item["shot_number"] for item in shots]
    if len(set(shot_numbers)) != len(shot_numbers):
        raise ValueError("shot_reviews contains duplicate shot_number values.")
    updated = _timestamp(value.get("updated_utc", ""), "updated_utc")
    return {
        "version": CONTINUITY_REVIEW_VERSION,
        "sibling_selection_policy": policy,
        "style_lock": style,
        "character_locks": sorted(character_locks, key=lambda item: item["character_id"]),
        "shot_reviews": sorted(shots, key=lambda item: item["shot_number"]),
        "updated_utc": updated,
    }


def _empty_reference_lock() -> dict[str, Any]:
    return {
        "locked": False,
        "reference_candidate_ids": [],
        "reference_assets": [],
        "positive_prompt": "",
        "negative_prompt": "",
        "notes": "",
        "updated_utc": "",
    }


def _normalize_reference_lock(
    value: Mapping[str, Any] | object,
    *,
    project_path: Path | None,
    label: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object.")
    _reject_unknown(
        value,
        {
            "locked",
            "reference_candidate_ids",
            "reference_assets",
            "positive_prompt",
            "negative_prompt",
            "notes",
            "updated_utc",
        },
        label,
    )
    return {
        "locked": bool(value.get("locked", False)),
        "reference_candidate_ids": _safe_id_list(
            value.get("reference_candidate_ids", []),
            f"{label}.reference_candidate_ids",
        ),
        "reference_assets": _reference_assets(
            value.get("reference_assets", []),
            project_path=project_path,
            field=f"{label}.reference_assets",
        ),
        "positive_prompt": _safe_text(value.get("positive_prompt", ""), f"{label}.positive_prompt", 20_000),
        "negative_prompt": _safe_text(value.get("negative_prompt", ""), f"{label}.negative_prompt", 20_000),
        "notes": _safe_text(value.get("notes", ""), f"{label}.notes", 10_000),
        "updated_utc": _timestamp(value.get("updated_utc", ""), f"{label}.updated_utc"),
    }


def _normalize_character_lock(
    value: Mapping[str, Any] | object,
    *,
    project_path: Path | None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Each character lock must be an object.")
    _reject_unknown(
        value,
        {
            "character_id",
            "locked",
            "reference_candidate_ids",
            "reference_assets",
            "identity_prompt",
            "negative_prompt",
            "notes",
            "updated_utc",
        },
        "character_lock",
    )
    character_id = _safe_id(value.get("character_id", ""), "character_id")
    base = _normalize_reference_lock(
        {
            "locked": value.get("locked", False),
            "reference_candidate_ids": value.get("reference_candidate_ids", []),
            "reference_assets": value.get("reference_assets", []),
            "positive_prompt": value.get("identity_prompt", ""),
            "negative_prompt": value.get("negative_prompt", ""),
            "notes": value.get("notes", ""),
            "updated_utc": value.get("updated_utc", ""),
        },
        project_path=project_path,
        label=f"character_lock[{character_id}]",
    )
    base["character_id"] = character_id
    base["identity_prompt"] = base.pop("positive_prompt")
    return {
        "character_id": base["character_id"],
        "locked": base["locked"],
        "reference_candidate_ids": base["reference_candidate_ids"],
        "reference_assets": base["reference_assets"],
        "identity_prompt": base["identity_prompt"],
        "negative_prompt": base["negative_prompt"],
        "notes": base["notes"],
        "updated_utc": base["updated_utc"],
    }


def _empty_shot_review(shot_number: int) -> dict[str, Any]:
    return {
        "shot_number": shot_number,
        "character_ids": [],
        "drift_labels": [],
        "retry_reason": "",
        "notes": "",
        "candidate_reviews": [],
        "updated_utc": "",
    }


def _normalize_shot_review(value: Mapping[str, Any] | object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Each shot review must be an object.")
    _reject_unknown(
        value,
        {
            "shot_number",
            "character_ids",
            "drift_labels",
            "retry_reason",
            "notes",
            "candidate_reviews",
            "updated_utc",
        },
        "shot_review",
    )
    shot = _positive_integer(value.get("shot_number"), "shot_number")
    raw_annotations = value.get("candidate_reviews", [])
    if not isinstance(raw_annotations, list):
        raise ValueError("candidate_reviews must be a list.")
    annotations = [_normalize_candidate_annotation(item) for item in raw_annotations]
    ids = [item["candidate_id"] for item in annotations]
    if len(set(ids)) != len(ids):
        raise ValueError(f"Shot {shot} has duplicate candidate review annotations.")
    return {
        "shot_number": shot,
        "character_ids": _safe_id_list(value.get("character_ids", []), "character_ids"),
        "drift_labels": _drift_labels(value.get("drift_labels", [])),
        "retry_reason": _safe_text(value.get("retry_reason", ""), "retry_reason", 4000),
        "notes": _safe_text(value.get("notes", ""), "notes", 10_000),
        "candidate_reviews": sorted(annotations, key=lambda item: item["candidate_id"]),
        "updated_utc": _timestamp(value.get("updated_utc", ""), "shot_review.updated_utc"),
    }


def _normalize_candidate_annotation(value: Mapping[str, Any] | object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Each candidate review annotation must be an object.")
    _reject_unknown(
        value,
        {
            "candidate_id",
            "reviewed",
            "drift_labels",
            "retry_reason",
            "notes",
            "motion_reviewed",
            "motion_issues",
            "motion_notes",
            "reviewed_utc",
        },
        "candidate_review",
    )
    return {
        "candidate_id": _safe_id(value.get("candidate_id", ""), "candidate_id"),
        "reviewed": bool(value.get("reviewed", False)),
        "drift_labels": _drift_labels(value.get("drift_labels", [])),
        "retry_reason": _safe_text(value.get("retry_reason", ""), "retry_reason", 4000),
        "notes": _safe_text(value.get("notes", ""), "notes", 10_000),
        "motion_reviewed": bool(value.get("motion_reviewed", False)),
        "motion_issues": _drift_labels(value.get("motion_issues", [])),
        "motion_notes": _safe_text(value.get("motion_notes", ""), "motion_notes", 10_000),
        "reviewed_utc": _timestamp(value.get("reviewed_utc", ""), "reviewed_utc"),
    }


def _assert_locked_references_preserved(
    current: Mapping[str, Any],
    proposed: Mapping[str, Any],
) -> None:
    _assert_reference_can_change(current["style_lock"], proposed["style_lock"], "style")
    proposed_characters = {
        item["character_id"]: item for item in proposed["character_locks"]
    }
    for lock in current["character_locks"]:
        if not lock["locked"]:
            continue
        character_id = lock["character_id"]
        replacement = proposed_characters.get(character_id)
        if replacement is None:
            raise ValueError(
                f"Character {character_id} reference lock must be explicitly unlocked before removal."
            )
        _assert_reference_can_change(lock, replacement, f"character {character_id}")


def _assert_reference_can_change(
    current: Mapping[str, Any],
    proposed: Mapping[str, Any],
    label: str,
) -> None:
    if not current.get("locked"):
        return
    fields = (
        "reference_candidate_ids",
        "reference_assets",
        "positive_prompt" if "positive_prompt" in current else "identity_prompt",
        "negative_prompt",
    )
    if not proposed.get("locked") or any(current.get(field) != proposed.get(field) for field in fields):
        raise ValueError(
            f"The {label} reference lock must be explicitly unlocked before it can change."
        )


def _reference_lock_blockers(
    lock: Mapping[str, Any],
    *,
    scope: str,
    candidates_by_id: Mapping[str, Mapping[str, Any]],
    candidates_by_path: Mapping[str, Mapping[str, Any]],
    subject: str = "",
) -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []
    label = f"character {subject}" if subject else scope
    if not lock["locked"]:
        blockers.append(
            _blocker(
                "continuity",
                f"{scope}_reference_unlocked",
                f"Lock the {label} continuity references.",
                subject=subject,
            )
        )
    reference_ids = lock["reference_candidate_ids"]
    reference_assets = lock["reference_assets"]
    if not reference_ids and not reference_assets:
        blockers.append(
            _blocker(
                "continuity",
                f"{scope}_reference_missing",
                f"Choose at least one reference for {label}.",
                subject=subject,
            )
        )
    missing_ids = [value for value in reference_ids if value not in candidates_by_id]
    missing_assets = [value for value in reference_assets if value not in candidates_by_path]
    if missing_ids or missing_assets:
        missing = missing_ids + missing_assets
        blockers.append(
            _blocker(
                "continuity",
                f"{scope}_reference_unavailable",
                f"Locked {label} references are unavailable: " + ", ".join(missing) + ".",
                subject=subject,
            )
        )
    invalid_candidates: list[str] = []
    non_selected_candidates: list[str] = []
    referenced = [
        *(candidates_by_id[value] for value in reference_ids if value in candidates_by_id),
        *(candidates_by_path[value] for value in reference_assets if value in candidates_by_path),
    ]
    for candidate in referenced:
        candidate_label = str(
            candidate.get("candidate_id") or candidate.get("path") or "reference"
        )
        if candidate.get("status") != "selected":
            non_selected_candidates.append(candidate_label)
        if candidate.get("asset_type") != "reference":
            invalid_candidates.append(candidate_label)
            continue
        if scope == "character":
            entity = _identity_key(candidate.get("entity", ""))
            if entity != _identity_key(subject):
                invalid_candidates.append(candidate_label)
    if invalid_candidates:
        blockers.append(
            _blocker(
                "continuity",
                f"{scope}_reference_mismatch",
                f"Locked {label} references have the wrong asset type or entity: "
                + ", ".join(dict.fromkeys(invalid_candidates))
                + ".",
                subject=subject,
            )
        )
    if non_selected_candidates:
        blockers.append(
            _blocker(
                "continuity",
                f"{scope}_reference_not_selected",
                f"Select every locked {label} reference before use: "
                + ", ".join(dict.fromkeys(non_selected_candidates))
                + ".",
                subject=subject,
            )
        )
    return blockers


def _reference_assets(
    value: object,
    *,
    project_path: Path | None,
    field: str,
) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ValueError(f"{field} must be a list.")
    result: list[str] = []
    for raw in value:
        text = str(raw or "").strip().replace("\\", "/")
        path = PurePosixPath(text)
        if not text or path.is_absolute() or ".." in path.parts or "." in path.parts:
            raise ValueError(f"{field} entries must be safe project-relative paths.")
        normalized = path.as_posix()
        if project_path is not None:
            root = project_path.resolve()
            target = (project_path / Path(*path.parts)).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"{field} entry escapes the project: {text}") from exc
        if normalized not in result:
            result.append(normalized)
    return result


def _validate_character_references(project_path: Path, model: Mapping[str, Any]) -> None:
    referenced = [
        *(item["character_id"] for item in model["character_locks"]),
        *(
            character_id
            for shot in model["shot_reviews"]
            for character_id in shot["character_ids"]
        ),
    ]
    _require_known_characters(project_path, referenced)


def _require_known_characters(project_path: Path, character_ids: Sequence[str]) -> None:
    requested = set(character_ids)
    if not requested:
        return
    path = project_path / "characters.json"
    if not path.exists():
        raise FileNotFoundError(f"Missing canonical character definitions: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, Mapping) or not isinstance(value.get("characters"), list):
        raise ValueError("characters.json must contain a characters list.")
    known = {
        str(item.get("id") or "").strip()
        for item in value["characters"]
        if isinstance(item, Mapping) and str(item.get("id") or "").strip()
    }
    unknown = sorted(requested - known)
    if unknown:
        raise ValueError(
            "Unknown character ids in continuity review: " + ", ".join(unknown)
        )


def _safe_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not SAFE_ID_PATTERN.fullmatch(text):
        raise ValueError(f"{field} must use 1-120 safe identifier characters.")
    return text


def _identity_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _safe_id_list(value: object, field: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ValueError(f"{field} must be a list.")
    return list(dict.fromkeys(_safe_id(item, field) for item in value))


def _drift_labels(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ValueError("drift_labels must be a list.")
    labels: list[str] = []
    for item in value:
        label = str(item or "").strip().lower()
        if not DRIFT_LABEL_PATTERN.fullmatch(label):
            raise ValueError(
                "Drift labels must use lowercase letters, numbers, hyphens, or underscores."
            )
        if label not in labels:
            labels.append(label)
    return labels


def _safe_text(value: object, field: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    text = value.strip()
    if len(text) > limit:
        raise ValueError(f"{field} must not exceed {limit} characters.")
    if redact_log_text(text) != text:
        raise ValueError(f"{field} must not contain a configured credential value.")
    return text


def _timestamp(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp.") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone.")
    return text


def _positive_integer(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer.")
    try:
        converted = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive integer.") from exc
    if converted < 1 or str(value).strip() not in {str(converted), f"{converted}.0"}:
        raise ValueError(f"{field} must be a positive integer.")
    return converted


def _candidate_shot(candidate: Mapping[str, Any]) -> int | None:
    try:
        return _positive_integer(candidate.get("shot_number"), "shot_number")
    except ValueError:
        return None


def _manifest_sibling_status(policy: str) -> str:
    return "generated" if policy == "keep_generated" else policy


def _reject_unknown(value: Mapping[str, Any], allowed: set[str], field: str) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"Unknown {field} fields are not allowed: {', '.join(unknown)}")


def _blocker(
    stage: str,
    code: str,
    message: str,
    *,
    subject: str = "",
) -> dict[str, str]:
    result = {"stage": stage, "code": code, "message": message}
    if subject:
        result["subject"] = subject
    return result


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
