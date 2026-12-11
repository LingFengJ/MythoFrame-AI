"""Local edit-plan helpers that do not render media."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from mythoframe.storage import atomic_write_text, project_locked


def build_draft_edit_plan(project_path: Path) -> dict[str, object]:
    shots = _read_csv(project_path / "shot_table.csv")
    video_prompts = {
        row["shot_number"]: row for row in _read_csv(project_path / "video_prompts.csv")
    }
    voice_lines = _read_csv(project_path / "voice_lines.csv")
    sound_cues = _read_csv(project_path / "sound_plan.csv")
    video_sound = _selected_video_sound(project_path)
    native_video_paths = {
        path for path, disposition in video_sound.items()
        if disposition == "native_audio_accepted"
    }
    existing_plan = _read_json_object(project_path / "edit_plan.json")
    continuity_plan = _read_json_object(project_path / "continuity_plan.json")
    continuity_rows = {
        int(item.get("shot_number") or 0): item
        for item in continuity_plan.get("shots", [])
        if isinstance(item, dict)
    }
    existing_subtitles = existing_plan.get("subtitles", [])
    preserve_subtitles = (
        [dict(item) for item in existing_subtitles if isinstance(item, dict)]
        if isinstance(existing_subtitles, list)
        else []
    )

    current = 0.0
    clips: list[dict[str, object]] = []
    subtitles: list[dict[str, object]] = []
    shot_timing: dict[str, tuple[str, str]] = {}

    for shot in shots:
        shot_number = int(shot["shot_number"])
        continuity = continuity_rows.get(shot_number, {})
        previous_continuity = continuity_rows.get(shot_number - 1, {})
        duration = _duration_seconds(shot["duration"])
        shot_timing[shot["shot_number"]] = (_timestamp(current), shot["duration"])
        video_row = video_prompts.get(shot["shot_number"], {})
        video_asset = video_row.get("selected_clip") or video_row.get("source_image") or (
            f"assets/video_clips/shot_{shot_number:03d}_clip_v001.mp4"
        )
        clips.append(
            {
                "shot_number": shot_number,
                "video_asset": video_asset,
                "start": _timestamp(current),
                "duration": shot["duration"],
                "include_native_audio": video_sound.get(video_asset, "unreviewed")
                not in {"intentionally_silent", "separate_audio_pending"},
                "sound_disposition": video_sound.get(video_asset, "unreviewed"),
                "transition_in": (
                    "fade" if previous_continuity.get("transition_out") == "fade" else "cut"
                ),
                "transition_out": (
                    "fade" if continuity.get("transition_out") == "fade" else "cut"
                ),
                "notes": " · ".join(
                    value for value in (
                        shot.get("visual_description", ""),
                        str(continuity.get("story_beat") or ""),
                        str(continuity.get("continuity_mode") or ""),
                        str(continuity.get("screen_direction") or ""),
                    ) if value
                ),
            }
        )
        for line in voice_lines:
            if (
                not preserve_subtitles
                and line.get("shot_number") == shot["shot_number"]
                and line.get("text")
            ):
                subtitles.append(
                    {
                        "shot_number": shot_number,
                        "start": _timestamp(current),
                        "duration": shot["duration"],
                        "speaker": line.get("speaker", ""),
                        "text": line.get("text", ""),
                    }
                )
        current += duration

    bible = _read_json_object(project_path / "project_bible.json")
    # Preserve reviewed within-shot caption offsets when rebuilding a draft
    # from an already rebased edit. Otherwise each render adds the endpoint
    # extension again and gradually drifts captions into later shots.
    old_starts = {
        str(c.get("shot_number")): _timestamp_seconds(str(c["start"]))
        for c in existing_plan.get("clips", [])
        if isinstance(c, dict) and "start" in c
    }
    for cue in preserve_subtitles:
        number = str(cue.get("shot_number"))
        if number not in old_starts or number not in shot_timing:
            continue
        delta = _timestamp_seconds(shot_timing[number][0]) - old_starts[number]
        for field in ("start", "end"):
            if field in cue:
                cue[field] = _timestamp(_timestamp_seconds(str(cue[field])) + delta)
    aspect_ratio = str(bible.get("aspect_ratio") or "16:9").strip()
    if aspect_ratio not in {"16:9", "9:16", "1:1"}:
        aspect_ratio = "16:9"
    return {
        "timeline": {
            "aspect_ratio": aspect_ratio,
            "runtime": f"{current:.1f}s",
            "frame_rate": "24fps",
        },
        "clips": clips,
        "audio": {
            "dialogue": _audio_items(
                [line for line in voice_lines if line.get("speaker", "").strip().casefold() not in {"narrator", "旁白", "narration", "voiceover"}],
                kind="dialogue",
                shot_timing=shot_timing,
                native_video_paths=native_video_paths,
            ),
            "narration": _audio_items(
                [line for line in voice_lines if line.get("speaker", "").strip().casefold() in {"narrator", "旁白", "narration", "voiceover"}],
                kind="narration",
                shot_timing=shot_timing,
                native_video_paths=native_video_paths,
            ),
            "ambience": _sound_items(sound_cues, "ambience", shot_timing),
            "music": _sound_items(sound_cues, "music", shot_timing),
            "sound_effects": _sound_items(sound_cues, "sfx", shot_timing),
        },
        "subtitles": preserve_subtitles or subtitles,
        "review_gates": ["pacing", "continuity", "audio balance", "caption timing"],
        "automation": {
            "rough_cut": "planned",
            "final_review_required": True,
        },
    }


@project_locked
def write_draft_edit_plan(project_path: Path) -> Path:
    target = project_path / "edit_plan.json"
    atomic_write_text(
        target,
        json.dumps(build_draft_edit_plan(project_path), ensure_ascii=False, indent=2) + "\n",
    )
    return target


@project_locked
def export_edit_manifest(project_path: Path, output_path: Path | None = None) -> Path:
    edit_plan = json.loads((project_path / "edit_plan.json").read_text(encoding="utf-8"))
    output = output_path or (project_path / "assets" / "exports" / "edit_manifest.txt")
    output.parent.mkdir(parents=True, exist_ok=True)

    lines = ["# MythoFrame Edit Manifest", ""]
    for clip in edit_plan.get("clips", []):
        lines.append(
            f"{clip.get('start')} | {clip.get('duration')} | "
            f"shot {clip.get('shot_number')} | {clip.get('video_asset')}"
        )
    lines.append("")
    lines.append("# Audio")
    audio = edit_plan.get("audio", {})
    if isinstance(audio, dict):
        for group, items in audio.items():
            for item in items:
                lines.append(f"{group}: {item}")
    atomic_write_text(output, "\n".join(lines).strip() + "\n")
    return output


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            {key: (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(file)
            if any((value or "").strip() for value in row.values())
        ]


def _duration_seconds(duration: str) -> float:
    if duration.endswith("s"):
        duration = duration[:-1]
    return float(duration)


def _timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, ms = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _audio_items(
    rows: list[dict[str, str]],
    kind: str,
    shot_timing: dict[str, tuple[str, str]],
    native_video_paths: set[str],
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for row in rows:
        asset = row.get("audio_asset")
        if (
            not asset
            or row.get("status", "").strip().casefold() == "native_audio_accepted"
            or asset in native_video_paths
        ):
            continue
        shot_number = row.get("shot_number", "")
        start, duration = shot_timing.get(shot_number, ("00:00:00.000", ""))
        item = {
            "kind": kind,
            "shot_number": shot_number,
            "asset": asset,
            "text": row.get("text", ""),
            "start": start,
        }
        if duration:
            item["duration"] = duration
        items.append(item)
    return items


def _sound_items(
    rows: list[dict[str, str]],
    cue_type: str,
    shot_timing: dict[str, tuple[str, str]],
) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for row in rows:
        if row.get("cue_type") != cue_type:
            continue
        if row.get("status", "").strip().casefold() == "native_audio_accepted":
            continue
        asset = row.get("audio_asset", "")
        if not asset:
            continue
        shot_number = row.get("shot_number", "")
        start, duration = shot_timing.get(shot_number, ("00:00:00.000", ""))
        start_seconds = _timestamp_seconds(start)
        timing = row.get("timing", "")
        offset = _cue_offset_seconds(timing)
        if offset is not None:
            start = _timestamp(start_seconds + offset)
            if duration:
                remaining = _duration_seconds(duration) - offset
                if remaining <= 0:
                    continue
                duration = f"{remaining:g}s"
        sustain = _cue_sustain_seconds(timing)
        if sustain is not None:
            duration = f"{sustain:g}s"
        item = {
            "shot_number": shot_number,
            "asset": asset,
            "description": row.get("description", ""),
            "timing": timing,
            "start": start,
        }
        if duration:
            item["duration"] = duration
        items.append(item)
    return items


def _cue_offset_seconds(value: str) -> float | None:
    match = re.match(r"^\s*at\s+(\d+(?:\.\d+)?)\s*s?\b", value, re.IGNORECASE)
    return max(0.0, float(match.group(1))) if match else None


def _cue_sustain_seconds(value: str) -> float | None:
    match = re.search(
        r"\bsustain(?:\s+for)?\s+(\d+(?:\.\d+)?)\s*s?\b",
        value,
        re.IGNORECASE,
    )
    if not match:
        return None
    duration = float(match.group(1))
    return duration if duration > 0 else None


def _timestamp_seconds(timestamp: str) -> float:
    hours, minutes, rest = timestamp.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(rest)


def _selected_video_sound(project_path: Path) -> dict[str, str]:
    manifest = project_path / "asset_manifest.json"
    if not manifest.exists():
        return {}
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    candidates = payload.get("candidates", []) if isinstance(payload, dict) else []
    return {
        str(item.get("path", "")): str(item.get("sound_disposition") or "unreviewed")
        for item in candidates
        if isinstance(item, dict)
        and item.get("asset_type") == "video_clip"
        and item.get("status") == "selected"
        and item.get("path")
    }


def _read_json_object(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return value if isinstance(value, dict) else {}
