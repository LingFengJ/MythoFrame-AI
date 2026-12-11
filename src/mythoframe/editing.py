"""Project-local edit, export, and rough-cut orchestration.

This module keeps the edit workspace file-first: ``edit_plan.json`` remains
canonical, exports are derived project assets, and a render can be replayed
from the durable job input without depending on browser state.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from io import StringIO
from pathlib import Path
from typing import Any

from mythoframe.assets import asset_path
from mythoframe.continuity import load_continuity_review, shot_review_blockers
from mythoframe.media import (
    import_asset,
    list_asset_candidates,
    load_asset_manifest,
    set_asset_status,
)
from mythoframe.renderer import (
    find_ffmpeg,
    render_rough_cut,
    render_settings_for_project,
    render_settings_identity,
)
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)
from mythoframe.subtitles import export_subtitles
from mythoframe.timeline import export_edit_manifest, write_draft_edit_plan


EXPORT_SUFFIXES = {".csv", ".edl", ".json", ".mp4", ".srt", ".txt", ".vtt"}

EDITOR_EXPORT_PATHS = {
    "shot-csv": "assets/exports/editor_shot_list.csv",
    "edl": "assets/exports/timeline.edl",
    "asset-list": "assets/exports/shot_asset_manifest.json",
}

MIN_EDIT_CLIP_SECONDS = 0.1
MAX_EDIT_CLIP_SECONDS = 60.0
MAX_EDIT_NOTES_LENGTH = 4_000
EDIT_TRANSITIONS = frozenset({"cut", "fade"})
EDIT_PACING_CONTROL_FIELDS = frozenset(
    {
        "shot_number",
        "duration_seconds",
        "include_native_audio",
        "notes",
        "transition_in",
        "transition_out",
    }
)


def edit_workspace_payload(project_path: Path) -> dict[str, Any]:
    """Return a browser-safe summary of the current edit and its blockers."""

    plan_path = project_path / "edit_plan.json"
    problems: list[dict[str, Any]] = []
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else {}
    except (OSError, json.JSONDecodeError) as exc:
        plan = {}
        problems.append(
            {
                "code": "invalid_edit_plan",
                "message": f"edit_plan.json cannot be read: {exc}",
            }
        )
    if not isinstance(plan, dict):
        plan = {}
        problems.append(
            {
                "code": "invalid_edit_plan",
                "message": "edit_plan.json must contain a JSON object.",
            }
        )

    candidates = list_asset_candidates(project_path)
    manifest = load_asset_manifest(project_path)
    selected_clips = {
        int(item["shot_number"]): item
        for item in candidates
        if item.get("asset_type") == "video_clip"
        and item.get("status") == "selected"
        and str(item.get("shot_number", "")).isdigit()
    }
    expected_shots = _shot_numbers(project_path)
    raw_clips = plan.get("clips", [])
    if not isinstance(raw_clips, list):
        raw_clips = []
        problems.append(
            {
                "code": "invalid_clips",
                "message": "edit_plan.json clips must be a list.",
            }
        )

    clips: list[dict[str, Any]] = []
    planned_seconds = 0.0
    seen_shots: set[int] = set()
    for index, raw_clip in enumerate(raw_clips, start=1):
        if not isinstance(raw_clip, dict):
            problems.append(
                {
                    "code": "invalid_clip",
                    "message": f"Edit clip {index} must be an object.",
                }
            )
            continue
        shot_number = _positive_int(raw_clip.get("shot_number"))
        duration = str(raw_clip.get("duration") or "").strip()
        duration_seconds = _duration_seconds(duration)
        relative = str(raw_clip.get("video_asset") or "").strip().replace("\\", "/")
        target, safe = _resolve_project_file(project_path, relative)
        exists = bool(relative and safe and target.is_file())
        selected = bool(
            shot_number
            and shot_number in selected_clips
            and str(selected_clips[shot_number].get("path") or "") == relative
        )
        if shot_number:
            seen_shots.add(shot_number)
        if (
            duration_seconds is None
            or not math.isfinite(duration_seconds)
            or not MIN_EDIT_CLIP_SECONDS <= duration_seconds <= MAX_EDIT_CLIP_SECONDS
        ):
            problems.append(
                {
                    "code": "invalid_clip_duration",
                    "shot_number": shot_number or "",
                    "message": (
                        f"Clip {index} duration must be between {MIN_EDIT_CLIP_SECONDS:g} "
                        f"and {MAX_EDIT_CLIP_SECONDS:g} seconds."
                    ),
                }
            )
        else:
            planned_seconds += duration_seconds
        for transition_field in ("transition_in", "transition_out"):
            transition = str(raw_clip.get(transition_field) or "").strip().lower()
            if transition not in EDIT_TRANSITIONS:
                problems.append(
                    {
                        "code": "unsupported_transition",
                        "shot_number": shot_number or "",
                        "message": (
                            f"Shot {shot_number or index} {transition_field} must be `cut` or `fade`."
                        ),
                    }
                )
        if not safe:
            problems.append(
                {
                    "code": "unsafe_clip_path",
                    "shot_number": shot_number or "",
                    "message": f"Clip {index} points outside the project.",
                }
            )
        elif not exists:
            problems.append(
                {
                    "code": "missing_clip",
                    "shot_number": shot_number or "",
                    "message": f"Clip {index} media is missing: {relative or 'no path'}.",
                }
            )
        if shot_number and not selected:
            problems.append(
                {
                    "code": "clip_not_selected",
                    "shot_number": shot_number,
                    "message": f"Shot {shot_number} does not use its explicitly selected video clip.",
                }
            )
        clips.append(
            {
                **raw_clip,
                "shot_number": shot_number or raw_clip.get("shot_number", ""),
                "duration_seconds": duration_seconds or 0.0,
                "exists": exists,
                "selected": selected,
                "media_url": f"/api/projects/{project_path.name}/media/{relative}" if exists else "",
            }
        )

    if not clips:
        problems.append(
            {
                "code": "no_edit_clips",
                "message": "Build a draft edit plan after selecting video clips.",
            }
        )
    for shot_number in expected_shots:
        if shot_number not in selected_clips:
            problems.append(
                {
                    "code": "missing_selected_clip",
                    "shot_number": shot_number,
                    "message": f"Shot {shot_number} needs one selected video clip.",
                }
            )
        if shot_number not in seen_shots:
            problems.append(
                {
                    "code": "shot_missing_from_edit",
                    "shot_number": shot_number,
                    "message": f"Shot {shot_number} is missing from the edit plan.",
                }
            )

    project_metadata = _project_metadata(project_path)
    rehearsal_only = (
        project_metadata["status"] == "fixture_ready"
        or project_metadata["source_type"] == "original_demo_fixture"
    )
    if not rehearsal_only:
        continuity_model = load_continuity_review(project_path)
        image_rows = _read_csv_rows(project_path / "image_prompts.csv")
        characters_value = _read_json_object(project_path / "characters.json")
        characters = (
            characters_value.get("characters", [])
            if isinstance(characters_value.get("characters", []), list)
            else []
        )
        for shot_number in expected_shots:
            gate = shot_review_blockers(
                continuity_model,
                manifest,
                image_rows,
                shot_number,
                characters=characters,
            )
            problems.extend(
                {
                    **item,
                    "shot_number": shot_number,
                }
                for item in gate["blockers"]
            )

    timeline = plan.get("timeline", {}) if isinstance(plan.get("timeline"), dict) else {}
    expected_aspect = project_metadata["aspect_ratio"]
    plan_aspect = str(timeline.get("aspect_ratio") or "").strip()
    if plan_aspect and plan_aspect != expected_aspect:
        problems.append(
            {
                "code": "aspect_ratio_mismatch",
                "message": f"Edit plan is {plan_aspect}; project target is {expected_aspect}.",
            }
        )

    subtitles = plan.get("subtitles", []) if isinstance(plan.get("subtitles"), list) else []
    audio = plan.get("audio", {}) if isinstance(plan.get("audio"), dict) else {}
    audio_items = sum(len(items) for items in audio.values() if isinstance(items, list))
    _append_prompt_audio_timing_gates(
        project_path,
        candidates,
        expected_shots,
        clips,
        subtitles,
        audio,
        planned_seconds,
        project_metadata,
        problems,
        rehearsal_only=rehearsal_only,
    )
    renderer = find_ffmpeg(project_path)
    if renderer is None:
        problems.append(
            {
                "code": "ffmpeg_unavailable",
                "message": "FFmpeg is required for a local rough-cut render.",
            }
        )

    exports = _export_payloads(project_path, candidates)
    selected_export = next(
        (item for item in reversed(exports) if item.get("selected") and item["suffix"] == ".mp4"),
        None,
    )
    automatic_preview = next(
        (
            item
            for item in reversed(exports)
            if item["suffix"] == ".mp4" and item.get("automatic_preview") is True
        ),
        None,
    )
    return {
        "plan_path": "edit_plan.json",
        "timeline": {
            **timeline,
            "aspect_ratio": plan_aspect or expected_aspect,
            "planned_seconds": round(planned_seconds, 3),
        },
        "clips": clips,
        "audio": audio,
        "audio_item_count": audio_items,
        "subtitles": subtitles,
        "subtitle_count": len(subtitles),
        "review_gates": plan.get("review_gates", []),
        "review_mode": "rehearsal" if rehearsal_only else "release",
        "blockers": _deduplicate_problems(problems),
        "render_ready": not problems,
        "ffmpeg_available": renderer is not None,
        "exports": exports,
        "selected_export": selected_export,
        "automatic_preview": automatic_preview,
    }


def build_project_edit_plan(
    project_path: Path,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        target = write_draft_edit_plan(project_path)
        return {
            "path": target.relative_to(project_path).as_posix(),
            "edit": edit_workspace_payload(project_path),
            "revision": project_revision(project_path),
        }


def save_edit_pacing(
    project_path: Path,
    controls: list[dict[str, Any]],
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Atomically save the browser-editable, per-shot pacing controls.

    The browser cannot provide media paths or replace arbitrary edit-plan data.
    Each control must cover the canonical shot list in its exact order, while
    this function updates only timing, native-audio inclusion, notes, and the
    explicitly supported cut-only transition policy. All other clip and plan
    fields, including selected video paths, remain value-for-value equivalent in
    the rewritten JSON model.
    """

    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        plan_path = project_path / "edit_plan.json"
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Cannot save pacing: edit_plan.json is invalid: {exc}") from exc
        if not isinstance(plan, dict):
            raise ValueError("Cannot save pacing: edit_plan.json must contain an object.")

        raw_clips = plan.get("clips")
        if not isinstance(raw_clips, list) or not raw_clips:
            raise ValueError("Cannot save pacing: edit_plan.json clips must be a non-empty list.")
        if not all(isinstance(clip, dict) for clip in raw_clips):
            raise ValueError("Cannot save pacing: every existing edit clip must be an object.")

        expected_shots = _shot_numbers(project_path)
        if not expected_shots or len(expected_shots) != len(set(expected_shots)):
            raise ValueError(
                "Cannot save pacing: shot_table.csv must contain a non-empty, unique shot order."
            )
        existing_shots = [_positive_int(clip.get("shot_number")) for clip in raw_clips]
        if existing_shots != expected_shots:
            raise ValueError(
                "Cannot save pacing: the existing edit plan must cover every canonical shot "
                f"in order {expected_shots}; found {existing_shots}."
            )

        normalized = _validate_pacing_controls(controls, expected_shots)
        current_seconds = 0.0
        updated_clips: list[dict[str, Any]] = []
        for existing, control in zip(raw_clips, normalized, strict=True):
            clip = dict(existing)
            duration_seconds = float(control["duration_seconds"])
            clip.update(
                {
                    "start": _seconds_timestamp(current_seconds),
                    "duration": f"{duration_seconds:g}s",
                    "include_native_audio": control["include_native_audio"],
                    "notes": control["notes"],
                    "transition_in": "cut",
                    "transition_out": "cut",
                }
            )
            updated_clips.append(clip)
            current_seconds += duration_seconds

        timeline = plan.get("timeline")
        if not isinstance(timeline, dict):
            raise ValueError("Cannot save pacing: edit_plan.json timeline must be an object.")
        updated_timeline = dict(timeline)
        updated_timeline["runtime"] = f"{current_seconds:g}s"
        plan["timeline"] = updated_timeline
        plan["clips"] = updated_clips
        atomic_write_text(
            plan_path,
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
        )
        return {
            "path": "edit_plan.json",
            "edit": edit_workspace_payload(project_path),
            "revision": project_revision(project_path),
        }


def _validate_pacing_controls(
    controls: object,
    expected_shots: list[int],
) -> list[dict[str, Any]]:
    if not isinstance(controls, list):
        raise ValueError("Pacing controls must be a JSON array.")
    if not all(isinstance(control, dict) for control in controls):
        raise ValueError("Every pacing control must be an object.")

    submitted_shots = [_positive_int(control.get("shot_number")) for control in controls]
    if submitted_shots != expected_shots:
        raise ValueError(
            "Pacing controls must cover every canonical shot exactly once and in order "
            f"{expected_shots}; found {submitted_shots}."
        )

    normalized: list[dict[str, Any]] = []
    for shot_number, control in zip(expected_shots, controls, strict=True):
        unknown = set(control) - EDIT_PACING_CONTROL_FIELDS
        missing = EDIT_PACING_CONTROL_FIELDS - set(control)
        if unknown or missing:
            details: list[str] = []
            if missing:
                details.append(f"missing {sorted(missing)}")
            if unknown:
                details.append(f"unsupported {sorted(unknown)}")
            raise ValueError(f"Shot {shot_number} pacing control has {'; '.join(details)}.")

        value = control["duration_seconds"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise ValueError(f"Shot {shot_number} duration_seconds must be a finite JSON number.")
        duration_seconds = float(value)
        if not MIN_EDIT_CLIP_SECONDS <= duration_seconds <= MAX_EDIT_CLIP_SECONDS:
            raise ValueError(
                f"Shot {shot_number} duration_seconds must be between "
                f"{MIN_EDIT_CLIP_SECONDS:g} and {MAX_EDIT_CLIP_SECONDS:g} seconds."
            )

        include_native_audio = control["include_native_audio"]
        if not isinstance(include_native_audio, bool):
            raise ValueError(f"Shot {shot_number} include_native_audio must be a boolean.")

        notes = control["notes"]
        if not isinstance(notes, str):
            raise ValueError(f"Shot {shot_number} notes must be a string.")
        if len(notes) > MAX_EDIT_NOTES_LENGTH:
            raise ValueError(
                f"Shot {shot_number} notes exceed the {MAX_EDIT_NOTES_LENGTH}-character limit."
            )

        for field in ("transition_in", "transition_out"):
            transition = control[field]
            if not isinstance(transition, str) or transition.strip().lower() not in EDIT_TRANSITIONS:
                raise ValueError(
                    f"Shot {shot_number} {field} must be `cut` or `fade`."
                )

        normalized.append(
            {
                **control,
                "duration_seconds": duration_seconds,
                "transition_in": str(control["transition_in"]).strip().lower(),
                "transition_out": str(control["transition_out"]).strip().lower(),
            }
        )
    return normalized


def export_project_sidecar(
    project_path: Path,
    kind: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    """Export a manifest or subtitle sidecar without accepting a server path."""

    with project_lock(project_path):
        revision = assert_project_revision(project_path, expected_revision)
        if kind == "manifest":
            output = export_edit_manifest(project_path)
        elif kind in {"srt", "vtt"}:
            output = export_subtitles(project_path, fmt=kind)
        elif kind in EDITOR_EXPORT_PATHS:
            output = _export_editor_sidecar(project_path, kind, revision=revision)
        else:
            valid = ", ".join(("manifest", "srt", "vtt", *EDITOR_EXPORT_PATHS))
            raise ValueError(f"Export kind must be one of: {valid}.")
        relative = output.relative_to(project_path).as_posix()
        return {
            "kind": kind,
            "path": relative,
            "media_url": f"/api/projects/{project_path.name}/media/{relative}",
            "bytes": output.stat().st_size,
            "revision": project_revision(project_path),
        }


def _export_editor_sidecar(project_path: Path, kind: str, *, revision: str) -> Path:
    """Write one portable NLE handoff derived from canonical edit selections."""

    model = _editor_export_model(project_path, revision=revision)
    if kind == "shot-csv":
        content = _editor_shot_csv(model)
    elif kind == "edl":
        content = _editor_cmx_edl(model)
    elif kind == "asset-list":
        content = json.dumps(model, ensure_ascii=False, indent=2) + "\n"
    else:  # pragma: no cover - guarded by the public dispatcher
        raise ValueError(f"Unknown editor export kind: {kind}")
    output = project_path / EDITOR_EXPORT_PATHS[kind]
    atomic_write_text(output, content, newline="")
    return output


def _editor_export_model(project_path: Path, *, revision: str) -> dict[str, Any]:
    """Freeze the edit plan and selected per-shot assets into a portable model."""

    plan_path = project_path / "edit_plan.json"
    try:
        plan_bytes = plan_path.read_bytes()
        plan = json.loads(plan_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot export editor handoff: edit_plan.json is invalid: {exc}") from exc
    if not isinstance(plan, dict) or not isinstance(plan.get("clips"), list):
        raise ValueError("Cannot export editor handoff: edit_plan.json clips must be a list.")
    if not plan["clips"]:
        raise ValueError("Cannot export editor handoff: edit_plan.json has no clips.")

    candidates = list_asset_candidates(project_path)
    selected = [item for item in candidates if item.get("status") == "selected"]
    selected_by_path = {
        str(item.get("path") or "").replace("\\", "/"): item
        for item in selected
        if item.get("path")
    }
    audio_plan = plan.get("audio", {}) if isinstance(plan.get("audio"), dict) else {}
    shots: list[dict[str, Any]] = []
    seen_shots: set[int] = set()

    for event, raw_clip in enumerate(plan["clips"], start=1):
        if not isinstance(raw_clip, dict):
            raise ValueError(f"Cannot export editor handoff: clip {event} must be an object.")
        shot_number = _positive_int(raw_clip.get("shot_number"))
        if shot_number is None or shot_number in seen_shots:
            raise ValueError(
                f"Cannot export editor handoff: clip {event} has a missing or duplicate shot number."
            )
        seen_shots.add(shot_number)
        for transition_field in ("transition_in", "transition_out"):
            transition = str(raw_clip.get(transition_field) or "").strip().lower()
            if transition not in EDIT_TRANSITIONS:
                raise ValueError(
                    f"Cannot export editor handoff: shot {shot_number} {transition_field} must be `cut` or `fade`."
                )
        duration_seconds = _duration_seconds(str(raw_clip.get("duration") or ""))
        record_in_seconds = _timestamp_seconds(str(raw_clip.get("start") or ""))
        if (
            duration_seconds is None
            or not math.isfinite(duration_seconds)
            or not MIN_EDIT_CLIP_SECONDS <= duration_seconds <= MAX_EDIT_CLIP_SECONDS
            or record_in_seconds is None
        ):
            raise ValueError(
                f"Cannot export editor handoff: shot {shot_number} has invalid start or duration."
            )

        video_path = str(raw_clip.get("video_asset") or "").strip().replace("\\", "/")
        video_target, video_safe = _resolve_project_file(project_path, video_path)
        video_candidate = selected_by_path.get(video_path)
        if (
            not video_path
            or not video_safe
            or not video_target.is_file()
            or video_candidate is None
            or video_candidate.get("asset_type") != "video_clip"
            or str(video_candidate.get("shot_number") or "") != str(shot_number)
        ):
            raise ValueError(
                f"Cannot export editor handoff: shot {shot_number} must reference its selected, "
                "project-local video clip."
            )

        storyboard_candidates = [
            item
            for item in selected
            if item.get("asset_type") == "storyboard"
            and str(item.get("shot_number") or "") == str(shot_number)
        ]
        for candidate in storyboard_candidates:
            relative = str(candidate.get("path") or "").strip().replace("\\", "/")
            target, safe = _resolve_project_file(project_path, relative)
            if not relative or not safe or not target.is_file():
                raise ValueError(
                    f"Cannot export editor handoff: selected storyboard for shot {shot_number} "
                    "must be a project-local file."
                )
        storyboards = [_editor_asset_record(item) for item in storyboard_candidates]
        audio: list[dict[str, Any]] = []
        for group, items in audio_plan.items():
            if not isinstance(items, list):
                continue
            for raw_item in items:
                if (
                    not isinstance(raw_item, dict)
                    or str(raw_item.get("shot_number") or "") != str(shot_number)
                ):
                    continue
                asset_path_value = str(raw_item.get("asset") or "").strip().replace("\\", "/")
                if not asset_path_value:
                    continue
                candidate = selected_by_path.get(asset_path_value)
                target, safe = _resolve_project_file(project_path, asset_path_value)
                if (
                    candidate is None
                    or candidate.get("asset_type") not in {"voice", "sfx", "music"}
                    or not safe
                    or not target.is_file()
                ):
                    raise ValueError(
                        f"Cannot export editor handoff: planned {group} for shot {shot_number} "
                        "must reference a selected, project-local audio asset."
                    )
                audio.append(
                    {
                        "group": str(group),
                        "start": str(raw_item.get("start") or ""),
                        "duration": str(raw_item.get("duration") or ""),
                        "asset": _editor_asset_record(candidate),
                    }
                )

        shots.append(
            {
                "event": event,
                "shot_number": shot_number,
                "timeline": {
                    "record_in": str(raw_clip.get("start") or ""),
                    "duration": str(raw_clip.get("duration") or ""),
                    "record_in_seconds": record_in_seconds,
                    "record_out_seconds": record_in_seconds + duration_seconds,
                    "duration_seconds": duration_seconds,
                    "source_in_seconds": float(raw_clip.get("source_in_seconds") or 0.0),
                },
                "transitions": {
                    "in": str(raw_clip["transition_in"]),
                    "out": str(raw_clip["transition_out"]),
                },
                "include_native_audio": bool(raw_clip.get("include_native_audio", True)),
                "sound_disposition": str(raw_clip.get("sound_disposition") or "unreviewed"),
                "notes": str(raw_clip.get("notes") or ""),
                "video": _editor_asset_record(video_candidate),
                "storyboards": storyboards,
                "audio": audio,
            }
        )

    timeline = plan.get("timeline", {}) if isinstance(plan.get("timeline"), dict) else {}
    return {
        "version": 1,
        "kind": "mythoframe_editor_shot_assets",
        "project": project_path.name,
        "source_revision": revision,
        "edit_plan": {
            "path": "edit_plan.json",
            "sha256": hashlib.sha256(plan_bytes).hexdigest(),
        },
        "timeline": {
            "frame_rate": _frame_rate(timeline.get("frame_rate")),
            "aspect_ratio": str(timeline.get("aspect_ratio") or _project_aspect_ratio(project_path)),
            "runtime": str(timeline.get("runtime") or ""),
        },
        "shots": shots,
    }


def _editor_asset_record(candidate: dict[str, object]) -> dict[str, Any]:
    media = candidate.get("media") if isinstance(candidate.get("media"), dict) else {}
    provenance = (
        candidate.get("provenance") if isinstance(candidate.get("provenance"), dict) else {}
    )
    return {
        "candidate_id": str(candidate.get("candidate_id") or ""),
        "asset_type": str(candidate.get("asset_type") or ""),
        "path": str(candidate.get("path") or "").replace("\\", "/"),
        "status": str(candidate.get("status") or ""),
        "version": candidate.get("version", 1),
        "shot_number": candidate.get("shot_number", ""),
        "line_id": candidate.get("line_id", ""),
        "cue_id": candidate.get("cue_id", ""),
        "provider": str(candidate.get("provider") or ""),
        "media": media,
        "provenance": provenance,
    }


def _editor_shot_csv(model: dict[str, Any]) -> str:
    buffer = StringIO(newline="")
    fields = [
        "event",
        "shot_number",
        "record_in",
        "record_out",
        "duration_seconds",
        "video_asset",
        "video_candidate_id",
        "storyboard_assets",
        "audio_assets",
        "include_native_audio",
        "sound_disposition",
        "transition_in",
        "transition_out",
        "notes",
        "source_revision",
        "edit_plan_sha256",
    ]
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for shot in model["shots"]:
        timeline = shot["timeline"]
        writer.writerow(
            {
                "event": shot["event"],
                "shot_number": shot["shot_number"],
                "record_in": timeline["record_in"],
                "record_out": _seconds_timestamp(timeline["record_out_seconds"]),
                "duration_seconds": f"{timeline['duration_seconds']:g}",
                "video_asset": shot["video"]["path"],
                "video_candidate_id": shot["video"]["candidate_id"],
                "storyboard_assets": ";".join(item["path"] for item in shot["storyboards"]),
                "audio_assets": ";".join(item["asset"]["path"] for item in shot["audio"]),
                "include_native_audio": str(shot["include_native_audio"]).lower(),
                "sound_disposition": shot["sound_disposition"],
                "transition_in": shot["transitions"]["in"],
                "transition_out": shot["transitions"]["out"],
                "notes": shot["notes"],
                "source_revision": model["source_revision"],
                "edit_plan_sha256": model["edit_plan"]["sha256"],
            }
        )
    return buffer.getvalue()


def _editor_cmx_edl(model: dict[str, Any]) -> str:
    frame_rate = int(model["timeline"]["frame_rate"])
    title = re.sub(r"[^A-Z0-9_]+", "_", str(model["project"]).upper()).strip("_")
    lines = [
        f"TITLE: {title or 'MYTHOFRAME'}",
        "FCM: NON-DROP FRAME",
        f"* SOURCE REVISION: {model['source_revision']}",
        f"* EDIT PLAN SHA256: {model['edit_plan']['sha256']}",
        "",
    ]
    for shot in model["shots"]:
        timeline = shot["timeline"]
        source_seconds = float(timeline.get("source_in_seconds") or 0.0)
        source_in = _edl_timecode(source_seconds, frame_rate)
        source_out = _edl_timecode(source_seconds + timeline["duration_seconds"], frame_rate)
        record_in = _edl_timecode(timeline["record_in_seconds"], frame_rate)
        record_out = _edl_timecode(timeline["record_out_seconds"], frame_rate)
        reel = f"SH{int(shot['shot_number']):06d}"
        lines.extend(
            [
                f"{int(shot['event']):03d}  {reel:<8} V     C        "
                f"{source_in} {source_out} {record_in} {record_out}",
                f"* FROM CLIP NAME: {shot['video']['path']}",
                f"* SHOT: {shot['shot_number']}  CANDIDATE: {shot['video']['candidate_id']}",
            ]
        )
        for audio in shot["audio"]:
            lines.append(f"* AUDIO {str(audio['group']).upper()}: {audio['asset']['path']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _frame_rate(value: object) -> int:
    match = re.search(r"\d+(?:\.\d+)?", str(value or "24"))
    rate = round(float(match.group(0))) if match else 24
    return rate if rate > 0 else 24


def _seconds_timestamp(seconds: float) -> str:
    milliseconds = round(float(seconds) * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def _edl_timecode(seconds: float, frame_rate: int) -> str:
    total_frames = round(float(seconds) * frame_rate)
    hours, remainder = divmod(total_frames, 3600 * frame_rate)
    minutes, remainder = divmod(remainder, 60 * frame_rate)
    secs, frames = divmod(remainder, frame_rate)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}:{frames:02d}"


def render_job_input(project_path: Path, *, expected_revision: str | None) -> dict[str, Any]:
    """Validate and hash the exact canonical edit a local render will consume."""

    with project_lock(project_path):
        revision = assert_project_revision(project_path, expected_revision)
        payload = edit_workspace_payload(project_path)
        if payload["blockers"]:
            summary = "; ".join(str(item["message"]) for item in payload["blockers"][:6])
            raise ValueError(f"Rough cut is not ready: {summary}")
        plan_bytes = (project_path / "edit_plan.json").read_bytes()
        prior_versions = [
            int(item.get("version") or 0)
            for item in list_asset_candidates(project_path)
            if item.get("asset_type") == "export" and item.get("label") == "rough_cut"
        ]
        render_settings = render_settings_identity(render_settings_for_project(project_path))
        return {
            "project_revision": revision,
            "edit_plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
            "planned_seconds": payload["timeline"]["planned_seconds"],
            "clip_count": len(payload["clips"]),
            "subtitle_count": payload["subtitle_count"],
            "audio_item_count": payload["audio_item_count"],
            "output_version": max(prior_versions, default=0) + 1,
            "render_settings": render_settings,
        }


def render_project_rough_cut(
    project_path: Path,
    *,
    job_id: str,
    expected_revision: str,
    input_hash: str = "",
    edit_plan_sha256: str = "",
    output_version: int = 1,
    render_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render and register one idempotent local export for a durable job."""

    candidate_id = f"local-render-{job_id}"
    with project_lock(project_path):
        existing = next(
            (
                item
                for item in list_asset_candidates(project_path)
                if item.get("candidate_id") == candidate_id
                and (project_path / str(item.get("path") or "")).is_file()
            ),
            None,
        )
        if existing is not None:
            return _render_output(existing, replayed=True)

        assert_project_revision(project_path, expected_revision)
        current_plan_hash = hashlib.sha256((project_path / "edit_plan.json").read_bytes()).hexdigest()
        if edit_plan_sha256 and current_plan_hash != edit_plan_sha256:
            raise ValueError("The edit plan changed after this render task was queued.")
        readiness = edit_workspace_payload(project_path)
        if readiness["blockers"]:
            summary = "; ".join(str(item["message"]) for item in readiness["blockers"][:6])
            raise ValueError(f"Rough cut is not ready: {summary}")

        if output_version < 1:
            raise ValueError("Render output_version must be positive.")
        label = "rough_cut"
        output = asset_path(
            project_path,
            "export",
            project_slug=project_path.name,
            label=label,
            version=output_version,
            ext="mp4",
        )
        settings = dict(render_settings or {})
        renderer_arguments = {
            key: settings[key]
            for key in (
                "width",
                "height",
                "frame_rate",
                "fit_policy",
                "subtitle_mode",
                "normalize_audio",
                "integrated_loudness_lufs",
                "true_peak_db",
                "loudness_range_lu",
                "native_audio_boundary_fade_seconds",
                "native_audio_tail_crossfade_seconds",
            )
            if key in settings
        }
        render_rough_cut(project_path, output, **renderer_arguments)
        imported = import_asset(
            project_path,
            output,
            "export",
            candidate_id=candidate_id,
            provider="local_renderer",
            model="deterministic-v1",
            settings=settings,
            job_id=job_id,
            input_hash=input_hash,
            notes="Deterministic local rough cut assembled from selected clips.",
            label=label,
            version=output_version,
            force=True,
        )
        set_asset_status(project_path, imported.candidate_id, status="selected")
        candidate = next(
            item
            for item in list_asset_candidates(project_path)
            if item.get("candidate_id") == imported.candidate_id
        )
        return _render_output(candidate, replayed=False)


def _render_output(candidate: dict[str, Any], *, replayed: bool) -> dict[str, Any]:
    return {
        "candidate_id": candidate.get("candidate_id", ""),
        "path": candidate.get("path", ""),
        "asset_type": "export",
        "media": candidate.get("media", {}),
        "replayed": replayed,
    }


def _export_payloads(
    project_path: Path,
    candidates: list[dict[str, object]],
) -> list[dict[str, Any]]:
    selected_paths = {
        str(item.get("path") or "")
        for item in candidates
        if item.get("asset_type") == "export" and item.get("status") == "selected"
    }
    candidate_by_path = {
        str(item.get("path") or ""): item
        for item in candidates
        if item.get("asset_type") == "export" and str(item.get("path") or "")
    }
    outputs: list[dict[str, Any]] = []
    directory = project_path / "assets" / "exports"
    if not directory.exists():
        return outputs
    for output in sorted(directory.iterdir(), key=lambda item: item.stat().st_mtime):
        if not output.is_file() or output.suffix.lower() not in EXPORT_SUFFIXES:
            continue
        relative = output.relative_to(project_path).as_posix()
        candidate = candidate_by_path.get(relative, {})
        provenance = candidate.get("provenance", {})
        if not isinstance(provenance, dict):
            provenance = {}
        settings = provenance.get("settings", {})
        if not isinstance(settings, dict):
            settings = {}
        automatic_preview = bool(
            candidate.get("label") == "automatic_preview"
            or provenance.get("import_method") == "local_automatic_preview"
        )
        sidecars: list[dict[str, Any]] = []
        if output.suffix.lower() == ".mp4":
            for sidecar_suffix, sidecar_label in ((".srt", "Subtitles"), (".render.json", "Render report")):
                sidecar = output.with_suffix(sidecar_suffix)
                if sidecar.is_file():
                    sidecar_relative = sidecar.relative_to(project_path).as_posix()
                    sidecars.append(
                        {
                            "label": sidecar_label,
                            "name": sidecar.name,
                            "path": sidecar_relative,
                            "bytes": sidecar.stat().st_size,
                            "media_url": f"/api/projects/{project_path.name}/media/{sidecar_relative}",
                        }
                    )
        outputs.append(
            {
                "name": output.name,
                "path": relative,
                "suffix": output.suffix.lower(),
                "bytes": output.stat().st_size,
                "selected": relative in selected_paths,
                "media_url": f"/api/projects/{project_path.name}/media/{relative}",
                "candidate_id": str(candidate.get("candidate_id") or ""),
                "status": str(candidate.get("status") or ""),
                "label": str(candidate.get("label") or ""),
                "notes": str(candidate.get("notes") or ""),
                "provider": str(provenance.get("provider_id") or candidate.get("provider") or ""),
                "automatic_preview": automatic_preview,
                "release_grade": settings.get("release_grade") is True,
                "human_review_required": settings.get("human_review_required") is True,
                "sidecars": sidecars,
            }
        )
    return outputs


def _append_prompt_audio_timing_gates(
    project_path: Path,
    candidates: list[dict[str, object]],
    expected_shots: list[int],
    clips: list[dict[str, Any]],
    subtitles: list[object],
    audio: dict[str, object],
    planned_seconds: float,
    project_metadata: dict[str, str],
    problems: list[dict[str, Any]],
    *,
    rehearsal_only: bool,
) -> None:
    """Append conservative release gates; explicit fixtures stay rehearsal-only."""

    if rehearsal_only:
        return

    image_rows = _read_csv_rows(project_path / "image_prompts.csv")
    video_rows = {
        int(value): row
        for row in _read_csv_rows(project_path / "video_prompts.csv")
        if (value := str(row.get("shot_number") or "").strip()).isdigit()
    }
    selected_images = {
        int(item["shot_number"]): str(item.get("path") or "")
        for item in candidates
        if item.get("asset_type") == "storyboard"
        and item.get("status") == "selected"
        and str(item.get("shot_number", "")).isdigit()
    }
    selected_videos = {
        int(item["shot_number"]): item
        for item in candidates
        if item.get("asset_type") == "video_clip"
        and item.get("status") == "selected"
        and str(item.get("shot_number", "")).isdigit()
    }

    for shot_number in expected_shots:
        shot_images = [
            row
            for row in image_rows
            if str(row.get("shot_number") or "").strip() == str(shot_number)
        ]
        if not shot_images or any(not str(row.get("prompt") or "").strip() for row in shot_images):
            problems.append(
                _gate_problem(
                    "prompt",
                    "image_prompt_incomplete",
                    f"Shot {shot_number} needs complete positive image prompts.",
                    shot_number,
                )
            )
        video = video_rows.get(shot_number)
        if video is None or not str(video.get("prompt") or "").strip():
            problems.append(
                _gate_problem(
                    "motion",
                    "video_prompt_incomplete",
                    f"Shot {shot_number} needs an explicit, simple motion prompt.",
                    shot_number,
                )
            )
        elif str(video.get("source_image") or "").strip() != selected_images.get(shot_number, ""):
            problems.append(
                _gate_problem(
                    "prompt",
                    "selected_source_frame_mismatch",
                    f"Shot {shot_number} video prompt must use its selected storyboard frame.",
                    shot_number,
                )
            )
        selected_video = selected_videos.get(shot_number)
        if selected_video is not None:
            sound = str(selected_video.get("sound_disposition") or "unreviewed")
            if sound == "unreviewed":
                problems.append(
                    _gate_problem(
                        "audio",
                        "clip_sound_unreviewed",
                        f"Review the sound disposition of Shot {shot_number}'s selected clip.",
                        shot_number,
                    )
                )
            elif sound == "separate_audio_pending":
                problems.append(
                    _gate_problem(
                        "audio",
                        "separate_audio_pending",
                        f"Shot {shot_number} is still waiting for its separate audio layer.",
                        shot_number,
                    )
                )

    clip_by_shot = {
        int(clip["shot_number"]): clip
        for clip in clips
        if _positive_int(clip.get("shot_number")) is not None
    }
    native_audio_shots: set[int] = set()
    for shot_number, video_candidate in selected_videos.items():
        clip = clip_by_shot.get(shot_number)
        media = video_candidate.get("media", {})
        if (
            clip
            and str(video_candidate.get("sound_disposition") or "") == "native_audio_accepted"
            and str(clip.get("video_asset") or "") == str(video_candidate.get("path") or "")
            and clip.get("include_native_audio") is True
            and str(clip.get("sound_disposition") or "") == "native_audio_accepted"
            and isinstance(media, dict)
            and media.get("has_audio") is True
        ):
            native_audio_shots.add(shot_number)

    voice_rows = _read_csv_rows(project_path / "voice_lines.csv")
    spoken_lines = [row for row in voice_rows if str(row.get("text") or "").strip()]
    for row in spoken_lines:
        asset = str(row.get("audio_asset") or "").strip()
        shot_number = _positive_int(row.get("shot_number")) or ""
        delivered_natively = (
            str(row.get("status") or "").strip().casefold() == "native_audio_accepted"
            and shot_number in native_audio_shots
        )
        if not delivered_natively and (not asset or not _project_asset_exists(project_path, asset)):
            problems.append(
                _gate_problem(
                    "audio",
                    "voice_audio_missing",
                    f"Voice line {row.get('line_id') or '?'} needs a selected local audio asset.",
                    shot_number,
                )
            )
    if spoken_lines and len(subtitles) < len(spoken_lines):
        problems.append(
            _gate_problem(
                "timing",
                "subtitle_coverage_incomplete",
                "Every spoken line needs a timed subtitle cue.",
            )
        )

    sound_rows = _read_csv_rows(project_path / "sound_plan.csv")
    clip_timing = {
        int(clip["shot_number"]): (
            _timestamp_seconds(str(clip.get("start") or "")),
            float(clip.get("duration_seconds") or 0.0),
        )
        for clip in clips
        if _positive_int(clip.get("shot_number")) is not None
    }
    for row in sound_rows:
        cue_status = str(row.get("status") or "").strip().casefold()
        if cue_status in {"not_applicable", "omitted", "omitted_optional", "optional", "rejected"}:
            continue
        cue_type = str(row.get("cue_type") or "").strip()
        description = str(row.get("description") or "").strip()
        if cue_type not in {"ambience", "music", "sfx"} or not description:
            continue
        asset = str(row.get("audio_asset") or "").strip()
        shot_number = _positive_int(row.get("shot_number"))
        delivered_natively = (
            cue_status == "native_audio_accepted"
            and shot_number in native_audio_shots
        )
        if not delivered_natively and (not asset or not _project_asset_exists(project_path, asset)):
            problems.append(
                _gate_problem(
                    "audio",
                    "sound_cue_audio_missing",
                    f"Sound cue {row.get('cue_id') or '?'} ({cue_type}) needs a selected local asset.",
                    _positive_int(row.get("shot_number")) or "",
                )
            )
        timing = str(row.get("timing") or "").strip()
        if not timing:
            problems.append(
                _gate_problem(
                    "timing",
                    "sound_cue_timing_missing",
                    f"Sound cue {row.get('cue_id') or '?'} needs an explicit timing direction.",
                    shot_number or "",
                )
            )
        elif timing.lower().startswith("at "):
            offset = _cue_time_value(timing, "at")
            sustain = _cue_time_value(timing, "sustain")
            if offset is None:
                problems.append(
                    _gate_problem(
                        "timing",
                        "sound_cue_timing_invalid",
                        f"Sound cue {row.get('cue_id') or '?'} has invalid within-shot timing.",
                        shot_number or "",
                    )
                )
            elif shot_number in clip_timing:
                shot_start, shot_duration = clip_timing[shot_number]
                if shot_start is not None:
                    cue_start = shot_start + offset
                    cue_duration = sustain if sustain is not None else shot_duration - offset
                    if cue_duration <= 0 or cue_start + cue_duration > planned_seconds + 0.05:
                        problems.append(
                            _gate_problem(
                                "timing",
                                "sound_cue_outside_timeline",
                                f"Sound cue {row.get('cue_id') or '?'} extends outside the picture timeline.",
                                shot_number,
                            )
                        )

    bounds = _runtime_bounds(project_metadata["runtime"])
    if bounds is not None and not (bounds[0] - 0.05 <= planned_seconds <= bounds[1] + 0.05):
        problems.append(
            _gate_problem(
                "timing",
                "runtime_outside_target",
                f"Planned runtime {planned_seconds:.2f}s is outside target {project_metadata['runtime']}.",
            )
        )

    expected_start = 0.0
    for clip in clips:
        start = _timestamp_seconds(str(clip.get("start") or ""))
        if start is None or abs(start - expected_start) > 0.05:
            problems.append(
                _gate_problem(
                    "timing",
                    "clip_timeline_gap",
                    f"Shot {clip.get('shot_number') or '?'} does not start on the contiguous timeline.",
                    clip.get("shot_number") or "",
                )
            )
        expected_start += float(clip.get("duration_seconds") or 0.0)

    for index, cue in enumerate(subtitles, start=1):
        if not isinstance(cue, dict):
            problems.append(_gate_problem("timing", "invalid_subtitle", f"Subtitle cue {index} is invalid."))
            continue
        start = _timestamp_seconds(str(cue.get("start") or ""))
        duration = _duration_seconds(str(cue.get("duration") or ""))
        if start is None or duration is None or start < 0 or start + duration > planned_seconds + 0.05:
            problems.append(
                _gate_problem(
                    "timing",
                    "subtitle_outside_timeline",
                    f"Subtitle cue {index} falls outside the picture timeline.",
                    _positive_int(cue.get("shot_number")) or "",
                )
            )

    # The renderer accepts only project-local audio paths, but the gate also
    # makes the UI explain an empty or missing planned layer before queueing.
    for group, items in audio.items():
        if not isinstance(items, list):
            problems.append(_gate_problem("audio", "invalid_audio_group", f"Audio group {group} is invalid."))
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            asset = str(item.get("asset") or "").strip()
            if asset and not _project_asset_exists(project_path, asset):
                problems.append(
                    _gate_problem(
                        "audio",
                        "planned_audio_missing",
                        f"Planned {group} asset is missing: {asset}.",
                        _positive_int(item.get("shot_number")) or "",
                    )
                )


def _project_metadata(project_path: Path) -> dict[str, str]:
    bible = _read_json_object(project_path / "project_bible.json")
    project = bible.get("project", {}) if isinstance(bible.get("project", {}), dict) else {}
    return {
        "aspect_ratio": str(project.get("aspect_ratio") or "16:9"),
        "runtime": str(project.get("runtime") or ""),
        "source_type": str(project.get("source_type") or ""),
        "status": str(project.get("status") or "planning"),
    }


def _project_asset_exists(project_path: Path, relative: str) -> bool:
    normalized = relative.replace("\\", "/").lstrip("/")
    if not normalized.startswith("assets/"):
        return False
    target, safe = _resolve_project_file(project_path, normalized)
    return safe and target.is_file()


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            {str(key): str(value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(file)
            if any(str(value or "").strip() for value in row.values())
        ]


def _runtime_bounds(value: str) -> tuple[float, float] | None:
    numbers = [float(item) for item in re.findall(r"\d+(?:\.\d+)?", value)]
    if not numbers:
        return None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers[0], numbers[1]), max(numbers[0], numbers[1])


def _cue_time_value(value: str, keyword: str) -> float | None:
    pattern = (
        rf"^\s*{re.escape(keyword)}\s+(\d+(?:\.\d+)?)\s*s?\b"
        if keyword == "at"
        else rf"\b{re.escape(keyword)}(?:\s+for)?\s+(\d+(?:\.\d+)?)\s*s?\b"
    )
    match = re.search(pattern, value, re.IGNORECASE)
    if not match:
        return None
    seconds = float(match.group(1))
    return seconds if seconds >= 0 else None


def _timestamp_seconds(value: str) -> float | None:
    try:
        hours, minutes, rest = value.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(rest)
    except (TypeError, ValueError):
        return None


def _gate_problem(
    category: str,
    code: str,
    message: str,
    shot_number: object = "",
) -> dict[str, Any]:
    return {
        "category": category,
        "code": code,
        "message": message,
        "shot_number": shot_number,
    }


def _resolve_project_file(project_path: Path, relative: str) -> tuple[Path, bool]:
    target = (project_path / relative).resolve()
    try:
        target.relative_to(project_path.resolve())
    except ValueError:
        return target, False
    return target, True


def _project_aspect_ratio(project_path: Path) -> str:
    try:
        bible = json.loads((project_path / "project_bible.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "16:9"
    project = bible.get("project", {}) if isinstance(bible, dict) else {}
    return str(project.get("aspect_ratio") or "16:9") if isinstance(project, dict) else "16:9"


def _shot_numbers(project_path: Path) -> list[int]:
    path = project_path / "shot_table.csv"
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            int(value)
            for row in csv.DictReader(file)
            if (value := str(row.get("shot_number") or "").strip()).isdigit()
        ]


def _positive_int(value: object) -> int | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _duration_seconds(value: str) -> float | None:
    normalized = value.strip().lower().removesuffix("s").strip()
    try:
        return float(normalized)
    except ValueError:
        return None


def _deduplicate_problems(problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in problems:
        key = (
            str(item.get("code") or ""),
            str(item.get("shot_number") or ""),
            str(item.get("message") or ""),
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
