"""Read-only release readiness distinct from technical rough-cut QA.

Technical sequence QA can legitimately pass for a storyboard animatic.  This
module provides the stricter boundary used to decide whether an export may be
described as an accepted real-media cut.  It deliberately requires selected
motion clips, release-eligible voices, explicit source rights, and a human
quality review bound to the selected export's hash.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from mythoframe.media import load_asset_manifest
from mythoframe.native_audio_identity import native_audio_bindings_match
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)


RELEASE_REVIEW_CHECKS = (
    "motion_quality",
    "character_continuity",
    "voice_character_fit",
    "sound_design",
    "subtitle_legibility",
    "mix_balance",
)

_IMAGE_SUFFIXES = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
_SIMULATION_MARKERS = (
    "deterministic",
    "fixture",
    "local_renderer",
    "simulated",
    "simulation",
    "test-double",
)
_REHEARSAL_AUDIO_MARKERS = (
    "non-commercial",
    "noncommercial",
    "placeholder",
    "rehearsal",
    "replace before",
    "temporary voice",
)
_CLEARED_SOURCE_RIGHTS_STATUSES = frozenset(
    {
    "authorized",
    "cleared",
    "explicit_permission",
    "licensed",
    "licensed_for_intended_use",
    "original",
    "original_project_material",
    "original_project_test_material",
    "owned",
    "public_domain",
    "verified",
    }
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_INVALID_RIGHTS_EVIDENCE = frozenset(
    {
        "-",
        "false",
        "n/a",
        "na",
        "no",
        "none",
        "not applicable",
        "not_applicable",
        "pending",
        "tbd",
        "to be determined",
        "unknown",
        "unverified",
    }
)


def release_readiness_payload(
    project_path: Path,
    *,
    edit_plan: Mapping[str, Any] | None = None,
    technical_checks_passed: bool,
) -> dict[str, Any]:
    """Return the fail-closed real-media release gate for one project.

    ``technical_checks_passed`` is supplied by sequence QA so a release cannot
    be accepted when timing, render, subtitle, or mix checks are blocked.
    Human review remains explicit and is invalidated whenever the selected
    export hash changes.
    """

    root = Path(project_path).resolve()
    plan = dict(edit_plan) if isinstance(edit_plan, Mapping) else _json_object(root / "edit_plan.json")
    bible = _json_object(root / "project_bible.json")
    manifest = load_asset_manifest(root)
    raw_candidates = manifest.get("candidates", [])
    candidates = [item for item in raw_candidates if isinstance(item, Mapping)] if isinstance(raw_candidates, list) else []
    blockers: list[dict[str, Any]] = []

    raw_clips = plan.get("clips", [])
    clips = [item for item in raw_clips if isinstance(item, Mapping)] if isinstance(raw_clips, list) else []
    voice_lines = _csv_rows(root / "voice_lines.csv")
    sound_cues = _csv_rows(root / "sound_plan.csv")
    video_clip_count = 0
    still_clip_count = 0
    simulated_clip_count = 0
    selected_video_by_shot: dict[int, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
    for index, clip in enumerate(clips, start=1):
        shot_number = _positive_int(clip.get("shot_number"))
        relative = _relative_path(clip.get("video_asset"))
        candidate = _selected_candidate_for_path(
            candidates,
            relative,
            "video_clip",
            shot_number=shot_number,
        )
        suffix = Path(relative).suffix.casefold()
        mime = _candidate_mime(candidate)
        if suffix in _IMAGE_SUFFIXES or mime.startswith("image/"):
            still_clip_count += 1
            blockers.append(
                _finding(
                    "real_media",
                    "still_image_clip",
                    f"Shot {shot_number or index} uses a still image, so this export is an animatic rather than a video sequence.",
                    "Replace the storyboard frame with a selected provider-generated video clip.",
                    shot_number=shot_number or index,
                    path=relative,
                )
            )
            continue
        if candidate is None:
            blockers.append(
                _finding(
                    "real_media",
                    "selected_video_clip_missing",
                    f"Shot {shot_number or index} is not backed by its selected video_clip manifest candidate.",
                    "Import and select the real motion clip, then rebuild the edit plan.",
                    shot_number=shot_number or index,
                    path=relative,
                )
            )
            continue
        if not mime.startswith("video/"):
            blockers.append(
                _finding(
                    "real_media",
                    "video_media_unverified",
                    f"Shot {shot_number or index} has a selected video_clip but no verified video MIME type.",
                    "Re-import the provider output so media inspection records a video container and codec.",
                    shot_number=shot_number or index,
                    candidate_id=str(candidate.get("candidate_id") or ""),
                    mime_type=mime,
                )
            )
        video_clip_count += 1
        if shot_number is not None:
            selected_video_by_shot[shot_number] = (candidate, clip)
        simulated_candidate = _is_simulated_candidate(candidate)
        if simulated_candidate:
            simulated_clip_count += 1
            blockers.append(
                _finding(
                    "real_media",
                    "simulated_video_clip",
                    f"Shot {shot_number or index} uses deterministic or simulated video evidence.",
                    "Replace it with an imported result from the selected real generation workflow.",
                    shot_number=shot_number or index,
                    candidate_id=str(candidate.get("candidate_id") or ""),
                )
            )
        else:
            sound_disposition = str(candidate.get("sound_disposition") or "unreviewed").strip().casefold()
            if sound_disposition == "unreviewed":
                blockers.append(
                    _finding(
                        "release_audio",
                        "native_audio_unreviewed",
                        f"Shot {shot_number or index} uses a provider video whose native sound has not been reviewed.",
                        "Watch and listen to the selected clip, then explicitly accept its native audio or mark an eligible no-sound shot intentionally silent.",
                        shot_number=shot_number or index,
                        candidate_id=str(candidate.get("candidate_id") or ""),
                    )
                )
            elif sound_disposition == "separate_audio_pending":
                blockers.append(
                    _finding(
                        "release_audio",
                        "separate_audio_pending",
                        f"Shot {shot_number or index} is still waiting for its planned separate audio layer.",
                        "Finish and select the separate voice, ambience, and effects for this shot before release review.",
                        shot_number=shot_number or index,
                        candidate_id=str(candidate.get("candidate_id") or ""),
                    )
                )
            elif sound_disposition == "intentionally_silent":
                planned_lines = [
                    _positive_int(line.get("line_id")) or ""
                    for line in voice_lines
                    if _positive_int(line.get("shot_number")) == shot_number
                ]
                required_cues = [
                    str(cue.get("cue_id") or cue.get("description") or "").strip()
                    for cue in sound_cues
                    if _positive_int(cue.get("shot_number")) == shot_number
                    and _is_required_ambience_or_sfx(cue)
                ]
                if planned_lines or required_cues:
                    blockers.append(
                        _finding(
                            "release_audio",
                            "intentional_silence_conflicts_with_plan",
                            f"Shot {shot_number or index} is marked intentionally silent despite planned voice, ambience, or sound effects.",
                            "Accept verified native audio or finish the planned separate sound; intentional silence is only valid for a shot with no required sound.",
                            shot_number=shot_number or index,
                            candidate_id=str(candidate.get("candidate_id") or ""),
                            voice_line_ids=planned_lines,
                            sound_cue_ids=required_cues,
                        )
                    )
            elif sound_disposition == "native_audio_accepted":
                media = candidate.get("media", {})
                if not isinstance(media, Mapping) or media.get("has_audio") is not True:
                    blockers.append(
                        _finding(
                            "release_audio",
                            "native_audio_stream_missing",
                            f"Shot {shot_number or index} is marked native-audio accepted without a verified audio stream.",
                            "Re-import and inspect the clip, then repeat post-watch native-audio acceptance.",
                            shot_number=shot_number or index,
                            candidate_id=str(candidate.get("candidate_id") or ""),
                        )
                    )
                if (
                    clip.get("include_native_audio") is not True
                    or str(clip.get("sound_disposition") or "").strip().casefold()
                    != "native_audio_accepted"
                ):
                    blockers.append(
                        _finding(
                            "release_audio",
                            "native_audio_edit_link_missing",
                            f"Shot {shot_number or index}'s accepted native audio is not explicitly enabled in the canonical edit clip.",
                            "Repeat native-audio acceptance so the candidate, voice links, and edit plan are updated together.",
                            shot_number=shot_number or index,
                            candidate_id=str(candidate.get("candidate_id") or ""),
                        )
                    )
                native_review = candidate.get("native_audio_review")
                if not isinstance(native_review, Mapping) or not native_audio_bindings_match(
                    native_review,
                    voice_lines,
                    sound_cues,
                    shot_number=shot_number or index,
                ):
                    blockers.append(
                        _finding(
                            "release_audio",
                            "native_audio_plan_binding_stale",
                            f"Shot {shot_number or index}'s native-audio acceptance is not bound to the current voice and sound rows.",
                            "Play and accept the full selected clip again after every script, speaker, voice-style, cue, or timing change.",
                            shot_number=shot_number or index,
                            candidate_id=str(candidate.get("candidate_id") or ""),
                        )
                    )
            else:
                blockers.append(
                    _finding(
                        "release_audio",
                        "native_audio_unreviewed",
                        f"Shot {shot_number or index} has an unknown sound disposition and cannot be released.",
                        "Set a supported sound disposition through the clip review workflow.",
                        shot_number=shot_number or index,
                        candidate_id=str(candidate.get("candidate_id") or ""),
                        sound_disposition=sound_disposition,
                    )
                )

    if not clips:
        blockers.append(
            _finding(
                "real_media",
                "edit_clips_missing",
                "No canonical edit clips are available for release review.",
                "Build the edit from selected real video clips first.",
            )
        )

    release_voice_count = 0
    rehearsal_voice_count = 0
    native_voice_count = 0
    for line in voice_lines:
        line_id = _positive_int(line.get("line_id"))
        shot_number = _positive_int(line.get("shot_number"))
        relative = _relative_path(line.get("audio_asset"))
        candidate = _selected_candidate_for_path(
            candidates,
            relative,
            "voice",
            shot_number=shot_number,
            line_id=line_id,
        )
        if candidate is None:
            native_video = selected_video_by_shot.get(shot_number or 0)
            if native_video is not None:
                video_candidate, edit_clip = native_video
                video_path = _relative_path(video_candidate.get("path"))
                media = video_candidate.get("media", {})
                native_audio_verified = (
                    relative in {"", video_path}
                    and str(line.get("status") or "").strip().casefold()
                    in {"native_audio_accepted", "selected"}
                    and video_candidate.get("sound_disposition") == "native_audio_accepted"
                    and isinstance(media, Mapping)
                    and media.get("has_audio") is True
                    and edit_clip.get("include_native_audio") is True
                    and str(edit_clip.get("sound_disposition") or "").strip().casefold()
                    == "native_audio_accepted"
                )
                if native_audio_verified:
                    native_voice_count += 1
                    continue
                if relative == video_path:
                    blockers.append(
                        _finding(
                            "release_audio",
                            "native_voice_delivery_unverified",
                            f"Voice line {line_id or '?'} points to its selected video, but native audio is not fully accepted and included.",
                            "Set the selected clip sound_disposition to native_audio_accepted, verify media.has_audio=true, and include native audio in the edit.",
                            line_id=line_id or "",
                            shot_number=shot_number or "",
                            candidate_id=str(video_candidate.get("candidate_id") or ""),
                        )
                    )
                    continue
            blockers.append(
                _finding(
                    "release_audio",
                    "selected_voice_missing",
                    f"Voice line {line_id or '?'} is not backed by a selected voice candidate.",
                    "Import, select, and link the final voice performance for this line.",
                    line_id=line_id or "",
                    path=relative,
                )
            )
            continue
        if _is_rehearsal_audio(candidate):
            rehearsal_voice_count += 1
            blockers.append(
                _finding(
                    "release_audio",
                    "rehearsal_voice_asset",
                    f"Voice line {line_id or '?'} is explicitly marked as rehearsal, placeholder, temporary, or replacement-required audio.",
                    "Replace it with a rights-compatible performance that passed character-fit review.",
                    line_id=line_id or "",
                    candidate_id=str(candidate.get("candidate_id") or ""),
                )
            )
        else:
            release_voice_count += 1

    rights_status = _rights_status(bible)
    rights_evidence = _rights_evidence(bible)
    rights_cleared = bool(
        rights_status in _CLEARED_SOURCE_RIGHTS_STATUSES and rights_evidence
    )
    if not rights_cleared:
        blockers.append(
            _finding(
                "rights",
                "source_rights_not_cleared",
                "The source is not explicitly recorded as rights-cleared for its intended use.",
                "Record an owned, licensed, public-domain, or otherwise verified rights basis before release acceptance.",
                rights_status=rights_status,
                rights_evidence_present=bool(rights_evidence),
            )
        )

    selected_exports = [
        item
        for item in candidates
        if item.get("asset_type") == "export" and item.get("status") == "selected"
    ]
    selected_export = selected_exports[0] if len(selected_exports) == 1 else None
    export_sha256 = _candidate_sha256(selected_export)
    actual_export_sha256 = ""
    export_bytes_match_manifest = False
    if selected_export is None:
        blockers.append(
            _finding(
                "release_review",
                "selected_export_required",
                f"Release review requires exactly one selected export; found {len(selected_exports)}.",
                "Render and select the exact cut that will be reviewed.",
            )
        )
    elif not export_sha256:
        blockers.append(
            _finding(
                "release_review",
                "selected_export_hash_missing",
                "The selected export has no valid SHA-256 identity.",
                "Re-import or re-render the export so its media hash is recorded.",
            )
        )
    else:
        relative_export = _relative_path(selected_export.get("path"))
        try:
            export_path = _project_file(root, relative_export)
        except ValueError as exc:
            blockers.append(
                _finding(
                    "release_review",
                    "selected_export_path_invalid",
                    "The selected export path is not a safe project-relative path.",
                    "Re-import or re-render the export inside this project.",
                    path=relative_export,
                    error=str(exc),
                )
            )
        else:
            if not export_path.is_file():
                blockers.append(
                    _finding(
                        "release_review",
                        "selected_export_file_missing",
                        "The selected export file is missing from the project.",
                        "Restore or re-render the exact selected export before release review.",
                        path=relative_export,
                    )
                )
            else:
                try:
                    actual_export_sha256 = _file_sha256(export_path)
                except OSError as exc:
                    blockers.append(
                        _finding(
                            "release_review",
                            "selected_export_file_unreadable",
                            "The selected export bytes could not be read for identity verification.",
                            "Restore file access or re-render the export before release review.",
                            path=relative_export,
                            error=str(exc),
                        )
                    )
                else:
                    export_bytes_match_manifest = bool(
                        export_sha256 and actual_export_sha256 == export_sha256
                    )
                    if export_sha256 and not export_bytes_match_manifest:
                        blockers.append(
                            _finding(
                                "release_review",
                                "selected_export_bytes_changed",
                                "The current selected export bytes no longer match asset_manifest.json.",
                                "Re-import or re-render the export, then repeat the complete human review.",
                                path=relative_export,
                                manifest_sha256=export_sha256,
                                actual_sha256=actual_export_sha256,
                            )
                        )

    review = plan.get("quality_review", {})
    quality_review = review if isinstance(review, Mapping) else {}
    required_checks = [
        check
        for check in RELEASE_REVIEW_CHECKS
        if check != "voice_character_fit" or bool(voice_lines)
    ]
    missing_checks = [check for check in required_checks if quality_review.get(check) is not True]
    reviewed_utc = str(quality_review.get("reviewed_utc") or "").strip()
    bound_hash = str(quality_review.get("export_sha256") or "").strip().casefold()
    review_accepted = quality_review.get("accepted") is True
    if (
        not review_accepted
        or missing_checks
        or not _valid_timestamp(reviewed_utc)
        or not export_sha256
        or not export_bytes_match_manifest
        or bound_hash != export_sha256
    ):
        blockers.append(
            _finding(
                "release_review",
                "human_quality_acceptance_missing",
                "The exact selected export has not passed a complete human picture, continuity, voice, sound, subtitle, and mix review.",
                "Watch and listen to the final export, record every applicable quality check, and bind acceptance to its SHA-256.",
                missing_checks=missing_checks,
                reviewed_utc=reviewed_utc,
                export_hash_matches=bool(
                    export_bytes_match_manifest and bound_hash == export_sha256
                ),
            )
        )

    if not technical_checks_passed:
        blockers.append(
            _finding(
                "technical_qa",
                "technical_sequence_qa_blocked",
                "Technical sequence QA still has objective blockers.",
                "Resolve the sequence QA blockers before human release acceptance.",
            )
        )

    blockers = _deduplicate(blockers)
    if still_clip_count:
        classification = "animatic"
    elif video_clip_count == len(clips) and clips:
        classification = (
            "simulated_video_assets" if simulated_clip_count else "provider_video_assets"
        )
    else:
        classification = "incomplete"
    accepted = not blockers
    return {
        "scope": "real_media_release",
        "status": "accepted" if accepted else ("animatic_only" if classification == "animatic" else "blocked"),
        "classification": classification,
        "accepted": accepted,
        "technical_checks_passed": bool(technical_checks_passed),
        "rights_cleared": rights_cleared,
        "human_quality_review_accepted": bool(
            review_accepted
            and not missing_checks
            and _valid_timestamp(reviewed_utc)
            and export_sha256
            and export_bytes_match_manifest
            and bound_hash == export_sha256
        ),
        "selected_export": {
            "candidate_id": str(selected_export.get("candidate_id") or "") if selected_export else "",
            "path": str(selected_export.get("path") or "") if selected_export else "",
            "sha256": export_sha256,
            "actual_sha256": actual_export_sha256,
            "bytes_match_manifest": export_bytes_match_manifest,
        },
        "quality_review": {
            "accepted": review_accepted,
            "reviewed_utc": reviewed_utc,
            "reviewer": str(quality_review.get("reviewer") or ""),
            "notes": str(quality_review.get("notes") or ""),
            "export_sha256": bound_hash,
            "checks": {
                check: quality_review.get(check) is True
                for check in RELEASE_REVIEW_CHECKS
            },
        },
        "required_quality_checks": list(RELEASE_REVIEW_CHECKS),
        "summary": {
            "clip_count": len(clips),
            # This is a container/provenance classification only. Actual
            # motion quality is a required human attestation below.
            "video_clip_count": video_clip_count,
            "still_clip_count": still_clip_count,
            "simulated_clip_count": simulated_clip_count,
            "voice_line_count": len(voice_lines),
            "release_voice_count": release_voice_count,
            "native_voice_count": native_voice_count,
            "rehearsal_voice_count": rehearsal_voice_count,
            "blocker_count": len(blockers),
        },
        "blockers": blockers,
    }


def record_release_quality_review(
    project_path: Path,
    *,
    accepted: bool,
    checks: Mapping[str, Any],
    reviewer: str = "",
    notes: str = "",
    expected_revision: str | None,
) -> dict[str, Any]:
    """Atomically attest human review of the exact selected export.

    This is not automated proof of motion or creative quality.  The caller is
    explicitly asserting that a human watched and listened to the selected
    export.  Every check is mandatory, and the stored review is bound to the
    current file bytes as well as the manifest SHA-256.
    """

    if accepted is not True:
        raise ValueError("Release acceptance requires accepted=true.")
    if not isinstance(checks, Mapping):
        raise ValueError("Release quality checks must be a JSON object.")
    unknown = sorted(set(str(key) for key in checks) - set(RELEASE_REVIEW_CHECKS))
    if unknown:
        raise ValueError("Unknown release quality checks: " + ", ".join(unknown))
    missing = [check for check in RELEASE_REVIEW_CHECKS if checks.get(check) is not True]
    if missing:
        raise ValueError("Every release quality check must be affirmed: " + ", ".join(missing))
    reviewer = str(reviewer or "").strip()
    notes = str(notes or "").strip()
    if len(reviewer) > 200:
        raise ValueError("Release reviewer must not exceed 200 characters.")
    if len(notes) > 4000:
        raise ValueError("Release review notes must not exceed 4000 characters.")

    root = Path(project_path).resolve()
    with project_lock(root):
        assert_project_revision(root, expected_revision)
        plan_path = root / "edit_plan.json"
        plan = _json_object(plan_path)
        if not plan:
            raise ValueError("edit_plan.json must be a readable JSON object.")
        preflight = release_readiness_payload(
            root,
            edit_plan=plan,
            technical_checks_passed=True,
        )
        preflight_blockers = [
            item
            for item in preflight["blockers"]
            if item.get("code") != "human_quality_acceptance_missing"
        ]
        if preflight_blockers:
            summary = "; ".join(str(item.get("message") or "") for item in preflight_blockers[:6])
            raise ValueError("Real-media release preflight is blocked: " + summary)

        selected = preflight["selected_export"]
        relative = _relative_path(selected.get("path"))
        export_path = _project_file(root, relative)
        if not export_path.is_file():
            raise ValueError("The selected export file is missing.")
        actual_sha256 = _file_sha256(export_path)
        manifest_sha256 = str(selected.get("sha256") or "").casefold()
        if actual_sha256 != manifest_sha256:
            raise ValueError(
                "The selected export bytes no longer match asset_manifest.json; re-import or re-render before review."
            )

        review = {
            "accepted": True,
            "reviewed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "reviewer": reviewer,
            "notes": notes,
            "export_candidate_id": str(selected.get("candidate_id") or ""),
            "export_path": relative,
            "export_sha256": actual_sha256,
            **{check: True for check in RELEASE_REVIEW_CHECKS},
        }
        plan["quality_review"] = review
        atomic_write_text(plan_path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
        return {
            "quality_review": review,
            "revision": project_revision(root),
        }


def _json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _csv_rows(path: Path) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8", newline="") as file:
            return [
                {str(key): str(value or "").strip() for key, value in row.items()}
                for row in csv.DictReader(file)
                if any(str(value or "").strip() for value in row.values())
            ]
    except (FileNotFoundError, OSError, UnicodeDecodeError, csv.Error):
        return []


def _selected_candidate_for_path(
    candidates: list[Mapping[str, Any]],
    relative: str,
    asset_type: str,
    *,
    shot_number: int | None = None,
    line_id: int | None = None,
    cue_id: str | None = None,
) -> Mapping[str, Any] | None:
    matches = [
        item
        for item in candidates
        if item.get("asset_type") == asset_type
        and item.get("status") == "selected"
        and _relative_path(item.get("path")) == relative
        and (shot_number is None or _positive_int(item.get("shot_number")) == shot_number)
        and (line_id is None or _positive_int(item.get("line_id")) == line_id)
        and (cue_id is None or str(item.get("cue_id") or "").strip() == cue_id)
    ]
    return matches[0] if len(matches) == 1 else None


def _candidate_mime(candidate: Mapping[str, Any] | None) -> str:
    if candidate is None:
        return ""
    media = candidate.get("media", {})
    return str(media.get("mime_type") or "").strip().casefold() if isinstance(media, Mapping) else ""


def _candidate_sha256(candidate: Mapping[str, Any] | None) -> str:
    if candidate is None:
        return ""
    media = candidate.get("media", {})
    value = str(media.get("sha256") or "").strip().casefold() if isinstance(media, Mapping) else ""
    return value if _SHA256.fullmatch(value) else ""


def _candidate_text(candidate: Mapping[str, Any]) -> str:
    provenance = candidate.get("provenance", {})
    fields = [candidate.get("provider"), candidate.get("notes")]
    if isinstance(provenance, Mapping):
        fields.extend((provenance.get("provider_id"), provenance.get("model"), provenance.get("import_method")))
    return " ".join(str(value or "").casefold() for value in fields)


def _is_simulated_candidate(candidate: Mapping[str, Any]) -> bool:
    text = _candidate_text(candidate)
    return any(marker in text for marker in _SIMULATION_MARKERS)


def _is_rehearsal_audio(candidate: Mapping[str, Any]) -> bool:
    text = _candidate_text(candidate)
    return any(marker in text for marker in _REHEARSAL_AUDIO_MARKERS)


def _is_required_ambience_or_sfx(cue: Mapping[str, Any]) -> bool:
    cue_type = str(cue.get("cue_type") or cue.get("type") or "").strip().casefold()
    if cue_type not in {"ambience", "sfx"}:
        return False
    status = str(cue.get("status") or "").strip().casefold()
    return status not in {"not_applicable", "omitted", "optional", "rejected"}


def _rights_status(bible: Mapping[str, Any]) -> str:
    source = bible.get("source", {})
    if not isinstance(source, Mapping):
        return ""
    value = str(source.get("rights_status") or "").strip().casefold()
    return re.sub(r"[\s-]+", "_", value)


def _rights_evidence(bible: Mapping[str, Any]) -> str:
    source = bible.get("source", {})
    if not isinstance(source, Mapping):
        return ""
    value = str(
        source.get("license")
        or source.get("rights_evidence")
        or source.get("permission_evidence")
        or ""
    ).strip()
    return "" if value.casefold() in _INVALID_RIGHTS_EVIDENCE else value


def source_rights_cleared(project_path: Path) -> bool:
    """Return the same exact, fail-closed source-rights gate used by release QA."""

    bible = _json_object(Path(project_path).resolve() / "project_bible.json")
    return bool(
        _rights_status(bible) in _CLEARED_SOURCE_RIGHTS_STATUSES
        and _rights_evidence(bible)
    )


def local_generation_permitted(project_path: Path) -> bool:
    """Private local experimentation is separate from permission to publish."""
    if source_rights_cleared(project_path):
        return True
    source = _json_object(Path(project_path).resolve() / "project_bible.json").get("source", {})
    return bool(isinstance(source, dict) and source.get("rights_basis") == "private_study"
                and source.get("use_scope") == "local_private" and source.get("rights_confirmed_utc"))


def _relative_path(value: object) -> str:
    return str(value or "").strip().replace("\\", "/")


def _project_file(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute() or re.match(r"^[A-Za-z]:", relative):
        raise ValueError("Selected export path must be project-relative.")
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("Selected export path escapes the project.") from exc
    return target


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _valid_timestamp(value: str) -> bool:
    if not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _finding(
    category: str,
    code: str,
    message: str,
    action: str,
    **evidence: Any,
) -> dict[str, Any]:
    return {
        "category": category,
        "code": code,
        "message": message,
        "action": action,
        "evidence": evidence,
    }


def _deduplicate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        key = json.dumps(
            [item.get("category"), item.get("code"), item.get("evidence")],
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
