"""Project-local production choices and pure one-shot readiness checks.

The production profile is portable project metadata, not a credential store.
It records where an operator intends to generate media and the review evidence
needed before external uploads or paid work.  Secret-like fields are rejected
recursively so credentials remain in the OS keyring or ignored environment.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mythoframe.storage import atomic_write_text, project_lock


PRODUCTION_PROFILE_FILE = "production_profile.json"
PRODUCTION_PROFILE_VERSION = 1
PRODUCTION_STAGES = ("image", "video")
EXECUTION_MODES = ("manual_file", "codex_web", "api_command")
AUDIO_DISPOSITIONS = (
    "not_applicable",
    "unreviewed",
    "native_audio",
    "intentionally_silent",
    "separate_audio",
)

_SECRET_MARKERS = (
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "password",
    "private_key",
    "secret",
    "session_token",
    "token",
)


def default_production_profile() -> dict[str, Any]:
    """Return a fresh, safe profile with no selected external provider."""

    return {
        "version": PRODUCTION_PROFILE_VERSION,
        "stages": {
            "image": _default_stage("image"),
            "video": _default_stage("video"),
        },
        "rights_confirmations": [],
        "updated_utc": "",
    }


def load_production_profile(project_path: Path) -> dict[str, Any]:
    """Load and normalize a profile; missing/partial old files receive defaults."""

    path = project_path / PRODUCTION_PROFILE_FILE
    if not path.exists():
        return default_production_profile()
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError(f"Expected JSON object in {path}")
    _reject_secrets(value)
    return _normalize_profile(value)


def save_production_profile(project_path: Path, profile: Mapping[str, Any]) -> Path:
    """Validate and atomically persist a complete project production profile."""

    if not isinstance(profile, Mapping):
        raise ValueError("Production profile must be an object.")
    _reject_secrets(profile)
    normalized = _normalize_profile(profile)
    normalized["updated_utc"] = _utc_stamp()
    path = project_path / PRODUCTION_PROFILE_FILE
    with project_lock(project_path):
        atomic_write_text(path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    return path


def update_operator_choice(
    project_path: Path,
    stage: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge known fields into one image/video choice under a single project lock."""

    _require_stage(stage)
    if not isinstance(values, Mapping):
        raise ValueError("Operator choice must be an object.")
    _reject_secrets(values)
    with project_lock(project_path):
        profile = load_production_profile(project_path)
        merged = _merge_known(profile["stages"][stage], values)
        profile["stages"][stage] = _normalize_stage(stage, merged)
        profile["updated_utc"] = _utc_stamp()
        atomic_write_text(
            project_path / PRODUCTION_PROFILE_FILE,
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n",
        )
        return copy.deepcopy(profile)


def record_destination_rights_confirmation(
    project_path: Path,
    *,
    stage: str,
    shot_number: int,
    provider: str = "",
    model: str = "",
    site: str = "",
    destination_url: str = "",
    asset_ids: Sequence[str] = (),
    asset_paths: Sequence[str] = (),
    asset_hashes: Sequence[str] = (),
    scope: str = "upload_and_generation",
    confirmed_utc: str | None = None,
    notes: str = "",
    confirmation_id: str | None = None,
) -> dict[str, Any]:
    """Record approval for exact assets, provider, destination, stage, and shot."""

    _require_stage(stage)
    shot = _positive_integer(shot_number, "shot_number")
    with project_lock(project_path):
        profile = load_production_profile(project_path)
        choice = profile["stages"][stage]
        confirmation = _normalize_confirmation(
            {
                "confirmation_id": confirmation_id or uuid.uuid4().hex,
                "stage": stage,
                "shot_number": shot,
                "provider": provider or choice["provider"],
                "model": model or choice["model"],
                "site": site or choice["site"],
                "destination_url": destination_url or choice["url"],
                "asset_ids": list(asset_ids),
                "asset_paths": list(asset_paths),
                "asset_hashes": list(asset_hashes),
                "scope": scope,
                "confirmed_utc": confirmed_utc or _utc_stamp(),
                "notes": notes,
            }
        )
        confirmations = [
            item
            for item in profile["rights_confirmations"]
            if item["confirmation_id"] != confirmation["confirmation_id"]
        ]
        confirmations.append(confirmation)
        profile["rights_confirmations"] = confirmations
        profile["updated_utc"] = _utc_stamp()
        atomic_write_text(
            project_path / PRODUCTION_PROFILE_FILE,
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n",
        )
        return copy.deepcopy(confirmation)


def shot_production_readiness(
    profile: Mapping[str, Any],
    asset_manifest: Mapping[str, Any],
    shot_number: int,
    *,
    required_references: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Return a pure M4 readiness report from profile and manifest values only."""

    shot = _positive_integer(shot_number, "shot_number")
    if not isinstance(profile, Mapping) or not isinstance(asset_manifest, Mapping):
        raise ValueError("Profile and asset manifest must be objects.")
    normalized = _normalize_profile(profile)
    raw_candidates = asset_manifest.get("candidates", [])
    candidates = [item for item in raw_candidates if isinstance(item, Mapping)] if isinstance(raw_candidates, list) else []
    image_candidates = _shot_candidates(candidates, shot, {"storyboard"})
    video_candidates = _shot_candidates(candidates, shot, {"video_clip"})
    selected_images = [item for item in image_candidates if item.get("status") == "selected"]
    selected_videos = [item for item in video_candidates if item.get("status") == "selected"]
    selected_image = selected_images[0] if len(selected_images) == 1 else None
    selected_video = selected_videos[0] if len(selected_videos) == 1 else None

    all_blockers: list[dict[str, str]] = []
    reference_sets = required_references if isinstance(required_references, Mapping) else {}
    image_references = _reference_sequence(reference_sets.get("image", ()))
    video_references = _reference_sequence(reference_sets.get("video", ()))
    image_blockers = _choice_blockers(
        normalized,
        "image",
        shot,
        selected_image,
        required_references=image_references,
    )
    video_blockers = _choice_blockers(
        normalized,
        "video",
        shot,
        selected_image,
        required_references=video_references,
    )

    image_required = normalized["stages"]["image"]["candidate_count"]
    if len(image_candidates) < image_required:
        image_blockers.append(
            _blocker("image", "image_candidates_missing", f"Import at least {image_required} image candidates; found {len(image_candidates)}.")
        )
    if len(selected_images) != 1:
        image_blockers.append(
            _blocker("image", "selected_image_required", f"Select exactly one image candidate; found {len(selected_images)}.")
        )
    image_blockers.extend(_candidate_provenance_blockers("image", image_candidates))

    video_required = normalized["stages"]["video"]["candidate_count"]
    if selected_image is None:
        video_blockers.append(_blocker("video", "selected_source_image_required", "Select one source image before video generation."))
    if len(video_candidates) < video_required:
        video_blockers.append(
            _blocker("video", "video_candidates_missing", f"Import at least {video_required} video candidates; found {len(video_candidates)}.")
        )
    if len(selected_videos) != 1:
        video_blockers.append(
            _blocker("video", "selected_video_required", f"Select exactly one video candidate; found {len(selected_videos)}.")
        )
    video_blockers.extend(_candidate_provenance_blockers("video", video_candidates))
    video_blockers.extend(
        _audio_blockers(normalized["stages"]["video"], candidates, shot, selected_video)
    )

    all_blockers.extend(image_blockers)
    all_blockers.extend(video_blockers)
    return {
        "shot_number": shot,
        "ready": not all_blockers,
        "image": {
            "ready": not image_blockers,
            "candidate_count": len(image_candidates),
            "required_candidate_count": image_required,
            "selected_candidate_id": _candidate_id(selected_image),
            "rights_confirmation_id": _matching_confirmation_id(
                normalized,
                "image",
                shot,
                image_references,
            ),
            "blockers": image_blockers,
        },
        "video": {
            "ready": not video_blockers,
            "candidate_count": len(video_candidates),
            "required_candidate_count": video_required,
            "selected_candidate_id": _candidate_id(selected_video),
            "audio_disposition": normalized["stages"]["video"]["audio_disposition"],
            "rights_confirmation_id": _matching_confirmation_id(
                normalized,
                "video",
                shot,
                video_references,
            ),
            "blockers": video_blockers,
        },
        "blockers": all_blockers,
    }


def _default_stage(stage: str) -> dict[str, Any]:
    return {
        "execution_mode": "codex_web",
        "provider": "",
        "model": "",
        "site": "",
        "url": "",
        "candidate_count": 2 if stage == "image" else 1,
        "aspect_ratio": "16:9",
        "resolution": "720p",
        "duration_seconds": None if stage == "image" else 5.0,
        "audio_disposition": "not_applicable" if stage == "image" else "unreviewed",
        "operator_notes": "",
        "cost": {
            "paid": False,
            "unit_amount": None,
            "currency": "USD",
            "unit_label": "candidate",
            "estimate_notes": "",
        },
        "review": {
            "terms_url": "",
            "terms_reviewed_utc": "",
            "pricing_url": "",
            "pricing_reviewed_utc": "",
            "content_rules_url": "",
            "content_rules_reviewed_utc": "",
            "limits_notes": "",
            "download_format": "",
        },
    }


def _normalize_profile(value: Mapping[str, Any]) -> dict[str, Any]:
    version = value.get("version", PRODUCTION_PROFILE_VERSION)
    if not isinstance(version, int) or version < 1:
        raise ValueError("Production profile version must be a positive integer.")
    if version > PRODUCTION_PROFILE_VERSION:
        raise ValueError(f"Unsupported production profile version: {version}")

    stages_value = value.get("stages", {})
    stages = stages_value if isinstance(stages_value, Mapping) else {}
    # Accept the early top-level image/video draft shape when loading a partial file.
    result_stages = {
        stage: _normalize_stage(
            stage,
            stages.get(stage, value.get(stage, {}))
            if isinstance(stages.get(stage, value.get(stage, {})), Mapping)
            else {},
        )
        for stage in PRODUCTION_STAGES
    }
    raw_confirmations = value.get("rights_confirmations", [])
    if not isinstance(raw_confirmations, list):
        raise ValueError("rights_confirmations must be a list.")
    confirmations = [_normalize_confirmation(item) for item in raw_confirmations]
    updated = str(value.get("updated_utc") or "").strip()
    if updated:
        _validate_date_or_timestamp(updated, "updated_utc")
    return {
        "version": PRODUCTION_PROFILE_VERSION,
        "stages": result_stages,
        "rights_confirmations": confirmations,
        "updated_utc": updated,
    }


def _normalize_stage(stage: str, value: Mapping[str, Any]) -> dict[str, Any]:
    defaults = _default_stage(stage)
    merged = _merge_known(defaults, value)
    mode = str(merged["execution_mode"] or "").strip()
    if mode not in EXECUTION_MODES:
        raise ValueError(f"Unsupported execution_mode for {stage}: {mode}")
    candidate_count = _positive_integer(merged["candidate_count"], f"{stage}.candidate_count")
    if candidate_count > 20:
        raise ValueError(f"{stage}.candidate_count must not exceed 20.")
    duration = merged["duration_seconds"]
    if duration is not None:
        if isinstance(duration, bool):
            raise ValueError(f"{stage}.duration_seconds must be numeric or null.")
        try:
            duration = float(duration)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{stage}.duration_seconds must be numeric or null.") from exc
        if duration <= 0 or duration > 300:
            raise ValueError(f"{stage}.duration_seconds must be between 0 and 300.")
    audio = str(merged["audio_disposition"] or "").strip()
    if audio not in AUDIO_DISPOSITIONS:
        raise ValueError(f"Unsupported audio_disposition for {stage}: {audio}")
    if stage == "image" and audio != "not_applicable":
        raise ValueError("image.audio_disposition must be not_applicable.")

    cost = merged["cost"]
    amount = cost["unit_amount"]
    if amount is not None:
        if isinstance(amount, bool):
            raise ValueError(f"{stage}.cost.unit_amount must be numeric or null.")
        try:
            amount = float(amount)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{stage}.cost.unit_amount must be numeric or null.") from exc
        if amount < 0:
            raise ValueError(f"{stage}.cost.unit_amount cannot be negative.")

    review = merged["review"]
    for field in (
        "terms_url",
        "pricing_url",
        "content_rules_url",
    ):
        review[field] = _safe_url(str(review[field] or "").strip(), f"{stage}.review.{field}", allow_empty=True)
    for field in (
        "terms_reviewed_utc",
        "pricing_reviewed_utc",
        "content_rules_reviewed_utc",
    ):
        review[field] = str(review[field] or "").strip()
        if review[field]:
            _validate_date_or_timestamp(review[field], f"{stage}.review.{field}")

    return {
        "execution_mode": mode,
        "provider": str(merged["provider"] or "").strip(),
        "model": str(merged["model"] or "").strip(),
        "site": str(merged["site"] or "").strip(),
        "url": _safe_url(str(merged["url"] or "").strip(), f"{stage}.url", allow_empty=True),
        "candidate_count": candidate_count,
        "aspect_ratio": str(merged["aspect_ratio"] or "").strip(),
        "resolution": str(merged["resolution"] or "").strip(),
        "duration_seconds": duration,
        "audio_disposition": audio,
        "operator_notes": str(merged["operator_notes"] or "").strip(),
        "cost": {
            "paid": bool(cost["paid"]),
            "unit_amount": amount,
            "currency": str(cost["currency"] or "").strip().upper(),
            "unit_label": str(cost["unit_label"] or "").strip(),
            "estimate_notes": str(cost["estimate_notes"] or "").strip(),
        },
        "review": {
            key: str(review[key] or "").strip()
            for key in _default_stage(stage)["review"]
        },
    }


def _normalize_confirmation(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Each rights confirmation must be an object.")
    _reject_secrets(value)
    stage = str(value.get("stage") or "").strip()
    _require_stage(stage)
    confirmation_id = str(value.get("confirmation_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", confirmation_id):
        raise ValueError("confirmation_id must use 1-120 safe identifier characters.")
    provider = str(value.get("provider") or "").strip()
    model = str(value.get("model") or "").strip()
    site = str(value.get("site") or "").strip()
    if not provider or not site:
        raise ValueError("Rights confirmation requires provider and site.")
    confirmed = str(value.get("confirmed_utc") or "").strip()
    _validate_date_or_timestamp(confirmed, "confirmed_utc")
    scope = str(value.get("scope") or "upload_and_generation").strip()
    if scope != "upload_and_generation":
        raise ValueError(
            "Rights confirmation scope must be exactly `upload_and_generation`."
        )
    return {
        "confirmation_id": confirmation_id,
        "stage": stage,
        "shot_number": _positive_integer(value.get("shot_number"), "shot_number"),
        "provider": provider,
        "model": model,
        "site": site,
        "destination_url": _safe_url(
            str(value.get("destination_url") or "").strip(),
            "destination_url",
            allow_empty=False,
        ),
        "asset_ids": _string_list(value.get("asset_ids", []), "asset_ids"),
        "asset_paths": _asset_paths(value.get("asset_paths", [])),
        "asset_hashes": _hash_list(value.get("asset_hashes", [])),
        "scope": scope,
        "confirmed_utc": confirmed,
        "notes": str(value.get("notes") or "").strip(),
    }


def _choice_blockers(
    profile: Mapping[str, Any],
    stage: str,
    shot: int,
    selected_source_image: Mapping[str, Any] | None,
    *,
    required_references: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, str]]:
    choice = profile["stages"][stage]
    blockers: list[dict[str, str]] = []
    for field in ("provider", "model", "site", "url", "aspect_ratio", "resolution"):
        if not choice[field]:
            blockers.append(_blocker(stage, f"{stage}_{field}_missing", f"Configure {stage} {field.replace('_', ' ')}."))
    review = choice["review"]
    if not review["terms_url"] or not review["terms_reviewed_utc"]:
        blockers.append(_blocker(stage, f"{stage}_terms_unreviewed", "Record the terms link and review date."))
    if not review["content_rules_url"] or not review["content_rules_reviewed_utc"]:
        blockers.append(_blocker(stage, f"{stage}_content_rules_unreviewed", "Record the content-rules link and review date."))
    if not review["download_format"]:
        blockers.append(_blocker(stage, f"{stage}_download_format_missing", "Record the provider download format."))
    if choice["cost"]["paid"]:
        if choice["cost"]["unit_amount"] is None or not choice["cost"]["currency"]:
            blockers.append(_blocker(stage, f"{stage}_cost_missing", "Record paid unit cost and currency."))
        if not review["pricing_url"] or not review["pricing_reviewed_utc"]:
            blockers.append(_blocker(stage, f"{stage}_pricing_unreviewed", "Record the pricing link and review date."))

    confirmation = _matching_confirmation(profile, choice, stage, shot)
    if confirmation is None:
        blockers.append(
            _blocker(stage, f"{stage}_destination_rights_unconfirmed", "Confirm upload rights for this exact provider destination and shot.")
        )
    elif required_references:
        missing = confirmation_reference_gaps(confirmation, required_references)
        if missing:
            blockers.append(
                _blocker(
                    stage,
                    f"{stage}_reference_rights_unconfirmed",
                    "The destination confirmation does not cover every exact reference "
                    "ID, project file, and SHA-256 used by this shot: "
                    + ", ".join(missing)
                    + ".",
                )
            )
    elif stage == "video" and selected_source_image is not None:
        candidate_id = _candidate_id(selected_source_image)
        digest = _candidate_hash(selected_source_image)
        if candidate_id not in confirmation["asset_ids"] and (not digest or digest not in confirmation["asset_hashes"]):
            blockers.append(
                _blocker("video", "video_source_rights_unconfirmed", "The selected source image is not listed in the video destination confirmation.")
            )
    return blockers


def confirmation_reference_gaps(
    confirmation: Mapping[str, Any] | None,
    references: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Return exact reference evidence absent from one destination confirmation."""

    if not isinstance(confirmation, Mapping):
        return ["confirmation"]
    confirmed_ids = {
        str(value or "").strip()
        for value in confirmation.get("asset_ids", [])
        if str(value or "").strip()
    }
    confirmed_paths = {
        str(value or "").strip().replace("\\", "/")
        for value in confirmation.get("asset_paths", [])
        if str(value or "").strip()
    }
    confirmed_hashes = {
        str(value or "").strip().lower()
        for value in confirmation.get("asset_hashes", [])
        if str(value or "").strip()
    }
    gaps: list[str] = []
    for reference in _reference_sequence(references):
        path = str(reference.get("path") or "").strip().replace("\\", "/")
        digest = str(reference.get("sha256") or "").strip().lower()
        candidate_ids = [
            str(value or "").strip()
            for value in reference.get("candidate_ids", [])
            if str(value or "").strip()
        ]
        for candidate_id in candidate_ids:
            if candidate_id not in confirmed_ids:
                gaps.append(f"candidate:{candidate_id}")
        if not path or path not in confirmed_paths:
            gaps.append(f"file:{path or 'missing'}")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest not in confirmed_hashes:
            gaps.append(f"sha256:{digest or 'missing'}")
    return list(dict.fromkeys(gaps))


def confirmation_covers_references(
    confirmation: Mapping[str, Any] | None,
    references: Sequence[Mapping[str, Any]],
) -> bool:
    """Return whether one confirmation binds every reference ID, path, and hash."""

    return not confirmation_reference_gaps(confirmation, references)


def matching_destination_rights_confirmation(
    profile: Mapping[str, Any],
    stage: str,
    shot_number: int,
    references: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any] | None:
    """Return the latest destination confirmation that covers the exact references."""

    _require_stage(stage)
    normalized = _normalize_profile(profile)
    shot = _positive_integer(shot_number, "shot_number")
    choice = normalized["stages"][stage]
    confirmation = _matching_confirmation(normalized, choice, stage, shot)
    if confirmation is None:
        return None
    normalized_references = _reference_sequence(references)
    if normalized_references and not confirmation_covers_references(
        confirmation,
        normalized_references,
    ):
        return None
    return copy.deepcopy(dict(confirmation))


def matching_exact_destination_rights_confirmation(
    profile: Mapping[str, Any],
    *,
    stage: str,
    shot_number: int,
    provider: str,
    model: str,
    site: str,
    destination_url: str,
    references: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any] | None:
    """Match evidence to an explicit API destination instead of profile defaults."""

    _require_stage(stage)
    normalized = _normalize_profile(profile)
    shot = _positive_integer(shot_number, "shot_number")
    for confirmation in reversed(normalized["rights_confirmations"]):
        if not (
            confirmation["stage"] == stage
            and confirmation["shot_number"] == shot
            and confirmation["provider"] == provider
            and confirmation.get("model", "") == model
            and confirmation["site"] == site
            and confirmation["destination_url"] == destination_url
            and confirmation["scope"] == "upload_and_generation"
            and confirmation["confirmed_utc"]
        ):
            continue
        if references and not confirmation_covers_references(confirmation, references):
            continue
        return copy.deepcopy(dict(confirmation))
    return None


def _matching_confirmation_id(
    profile: Mapping[str, Any],
    stage: str,
    shot: int,
    references: Sequence[Mapping[str, Any]],
) -> str:
    choice = profile["stages"][stage]
    confirmation = _matching_confirmation(profile, choice, stage, shot)
    if confirmation is not None and references and not confirmation_covers_references(
        confirmation,
        references,
    ):
        confirmation = None
    return str(confirmation.get("confirmation_id") or "") if confirmation else ""


def _matching_confirmation(
    profile: Mapping[str, Any],
    choice: Mapping[str, Any],
    stage: str,
    shot: int,
) -> Mapping[str, Any] | None:
    for item in reversed(profile["rights_confirmations"]):
        if (
            item["stage"] == stage
            and item["shot_number"] == shot
            and item["provider"] == choice["provider"]
            and (
                not item.get("model", "")
                or item.get("model", "") == choice["model"]
            )
            and item["site"] == choice["site"]
            and item["destination_url"] == choice["url"]
            and item["confirmed_utc"]
        ):
            return item
    return None


def _candidate_provenance_blockers(stage: str, candidates: list[Mapping[str, Any]]) -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []
    for candidate in candidates:
        candidate_id = _candidate_id(candidate) or "unnamed candidate"
        provenance = candidate.get("provenance", {})
        if not isinstance(provenance, Mapping):
            provenance = {}
        missing: list[str] = []
        if not str(provenance.get("provider_id") or candidate.get("provider") or "").strip():
            missing.append("provider")
        if not str(provenance.get("model") or candidate.get("model") or "").strip():
            missing.append("model")
        settings = provenance.get(
            "settings", candidate.get("generation_settings", candidate.get("settings"))
        )
        if not isinstance(settings, Mapping) or not settings:
            missing.append("settings")
        request = next(
            (
                str(provenance.get(key) or candidate.get(key) or "").strip()
                for key in (
                    "job_id",
                    "request_id",
                    "remote_id",
                    "generation_job_id",
                    "provider_request_id",
                )
                if str(provenance.get(key) or candidate.get(key) or "").strip()
            ),
            "",
        )
        if not request:
            missing.append("request/job id")
        attempt = provenance.get(
            "attempt_number", candidate.get("attempt_number", candidate.get("attempt"))
        )
        if not _is_positive_integer(attempt):
            missing.append("attempt")
        if not str(candidate.get("notes") or "").strip():
            missing.append("notes")
        if not _candidate_hash(candidate):
            missing.append("SHA-256")
        if missing:
            blockers.append(
                _blocker(stage, f"{stage}_candidate_provenance_incomplete", f"{candidate_id} is missing {', '.join(missing)}.")
            )
    return blockers


def _audio_blockers(
    choice: Mapping[str, Any],
    candidates: list[Mapping[str, Any]],
    shot: int,
    selected_video: Mapping[str, Any] | None,
) -> list[dict[str, str]]:
    disposition = choice["audio_disposition"]
    if disposition in {"unreviewed", "not_applicable"}:
        return [_blocker("video", "audio_disposition_unreviewed", "Review native, silent, or separate-audio handling for the selected clip.")]
    if disposition == "native_audio" and selected_video is not None:
        media = selected_video.get("media", {})
        has_audio = selected_video.get("has_audio")
        if has_audio is not True and (not isinstance(media, Mapping) or media.get("has_audio") is not True):
            return [_blocker("video", "native_audio_unverified", "Selected video provenance does not confirm a native audio stream.")]
    if disposition == "separate_audio":
        selected_audio = [
            item
            for item in candidates
            if item.get("asset_type") in {"voice", "sfx", "music"}
            and item.get("status") == "selected"
            and (_candidate_shot(item) in {None, shot})
        ]
        if not selected_audio:
            return [_blocker("video", "separate_audio_missing", "Select at least one voice, sound-effect, or music asset for this shot.")]
    return []


def _shot_candidates(
    candidates: list[Mapping[str, Any]],
    shot: int,
    asset_types: set[str],
) -> list[Mapping[str, Any]]:
    return [
        item
        for item in candidates
        if item.get("asset_type") in asset_types and _candidate_shot(item) == shot
    ]


def _candidate_shot(candidate: Mapping[str, Any]) -> int | None:
    value = candidate.get("shot_number")
    if _is_positive_integer(value):
        return int(value)
    return None


def _candidate_id(candidate: Mapping[str, Any] | None) -> str:
    return str(candidate.get("candidate_id") or "").strip() if candidate is not None else ""


def _candidate_hash(candidate: Mapping[str, Any]) -> str:
    media = candidate.get("media", {})
    if not isinstance(media, Mapping):
        media = {}
    value = str(
        media.get("sha256") or candidate.get("file_sha256") or candidate.get("sha256") or ""
    ).strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


def _merge_known(defaults: Mapping[str, Any], updates: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(defaults))
    for key, value in updates.items():
        if key not in result:
            continue
        if isinstance(result[key], Mapping) and isinstance(value, Mapping):
            result[key] = _merge_known(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _reject_secrets(value: Any, path: str = "profile") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
            if any(marker in normalized for marker in _SECRET_MARKERS):
                raise ValueError(f"Secret-like field is not allowed in production profile: {path}.{key}")
            _reject_secrets(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_secrets(item, f"{path}[{index}]")


def _safe_url(value: str, field: str, *, allow_empty: bool) -> str:
    if not value:
        if allow_empty:
            return ""
        raise ValueError(f"{field} is required.")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{field} must be an http(s) URL.")
    if parsed.username or parsed.password:
        raise ValueError(f"{field} must not contain embedded credentials.")
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
        if any(marker in normalized for marker in _SECRET_MARKERS):
            raise ValueError(f"{field} must not contain secret-like query parameters.")
    return value


def _string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list.")
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def _asset_paths(value: Any) -> list[str]:
    paths = _string_list(value, "asset_paths")
    normalized: list[str] = []
    for raw in paths:
        path = raw.replace("\\", "/")
        parts = path.split("/")
        if (
            not path
            or path.startswith("/")
            or re.match(r"^[A-Za-z]:", path)
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ValueError("asset_paths entries must be safe project-relative paths.")
        if path not in normalized:
            normalized.append(path)
    return normalized


def _reference_sequence(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _hash_list(value: Any) -> list[str]:
    hashes = _string_list(value, "asset_hashes")
    normalized = [item.lower() for item in hashes]
    if any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in normalized):
        raise ValueError("asset_hashes entries must be SHA-256 hex digests.")
    return normalized


def _positive_integer(value: Any, field: str) -> int:
    if not _is_positive_integer(value):
        raise ValueError(f"{field} must be a positive integer.")
    return int(value)


def _is_positive_integer(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        converted = int(value)
    except (TypeError, ValueError):
        return False
    return converted > 0 and str(value).strip() in {str(converted), f"{converted}.0"}


def _validate_date_or_timestamp(value: str, field: str) -> None:
    if not value:
        raise ValueError(f"{field} is required.")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
        else:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date or timezone-aware timestamp.") from exc


def _require_stage(stage: str) -> None:
    if stage not in PRODUCTION_STAGES:
        raise ValueError(f"Unknown production stage {stage!r}; expected image or video.")


def _blocker(stage: str, code: str, message: str) -> dict[str, str]:
    return {"stage": stage, "code": code, "message": message}


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
