"""Subtitle export helpers."""

from __future__ import annotations

import csv
import hashlib
import json
import math
from pathlib import Path

from mythoframe.storage import atomic_write_text, project_locked


def subtitle_input_sha256(project_path: Path) -> str:
    """Hash the exact canonical cues and speaker-label policy that exports use."""

    payload = {
        "cues": _subtitle_cues(project_path),
        "speaker_labels": _speaker_labels_enabled(project_path),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@project_locked
def export_subtitles(project_path: Path, fmt: str = "srt", output_path: Path | None = None) -> Path:
    fmt = fmt.lower()
    if fmt not in ("srt", "vtt"):
        raise ValueError("Subtitle format must be `srt` or `vtt`.")

    cues = _subtitle_cues(project_path)
    output = output_path or (project_path / "assets" / "exports" / f"subtitles.{fmt}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "srt":
        atomic_write_text(output, _render_srt(cues))
    else:
        atomic_write_text(output, _render_vtt(cues))
    _record_subtitle_identity(project_path, output, fmt)
    return output


def _subtitle_cues(project_path: Path) -> list[dict[str, object]]:
    speaker_labels = _speaker_labels_enabled(project_path)
    edit_plan = project_path / "edit_plan.json"
    if edit_plan.exists():
        data = json.loads(edit_plan.read_text(encoding="utf-8"))
        subtitles = data.get("subtitles", [])
        if subtitles:
            return [
                {
                    "start": str(cue["start"]),
                    "duration": str(cue["duration"]),
                    "text": _cue_text(cue, speaker_labels=speaker_labels),
                }
                for cue in _clip_bound_cues(data, subtitles)
            ]

    return _cues_from_voice_and_shots(project_path, speaker_labels=speaker_labels)


def _clip_bound_cues(plan: dict, cues: list) -> list[dict]:
    """Keep shot-owned captions off the following shot's first display frame.

    Use concatenated durations, not rounded display starts. Both SRT and VTT
    have millisecond timestamps, so floor exclusive ends at a fractional cut.
    Unassigned cues and explicitly cross-shot dialogue retain authored timing.
    This only affects export; never rewrites the user's edit plan or review.
    """
    bounds = {}
    duplicates = set()
    cursor = 0.0
    for clip in plan.get("clips", []):
        duration = _duration_seconds(str(clip["duration"]))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Subtitle clip durations must be finite and positive.")
        key = str(clip.get("shot_number", ""))
        if key in bounds:
            duplicates.add(key)
        bounds[key] = (cursor, cursor + duration)
        cursor += duration
    result = []
    for original in cues:
        cue = dict(original)
        key = str(cue.get("shot_number", ""))
        if not key or key not in bounds or key in duplicates or cue.get("allow_cross_shot") is True:
            result.append(cue)
            continue
        clip_start, clip_end = bounds[key]
        start = _timestamp_seconds(str(cue["start"]))
        duration = _duration_seconds(str(cue["duration"]))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Subtitle duration must be finite and positive.")
        start_ms = max(round(start * 1000), math.ceil(clip_start * 1000 - 1e-6))
        end_ms = math.floor(min(start + duration, clip_end) * 1000 + 1e-6)
        if end_ms <= start_ms:
            raise ValueError("Shot-owned subtitle does not overlap its clip; recheck caption timing.")
        cue.update(start=_timestamp(start_ms / 1000), duration=f"{(end_ms-start_ms)/1000:.9f}s")
        result.append(cue)
    return result


def _cues_from_voice_and_shots(
    project_path: Path,
    *,
    speaker_labels: bool,
) -> list[dict[str, object]]:
    shots = _read_csv(project_path / "shot_table.csv")
    voice = _read_csv(project_path / "voice_lines.csv")
    shot_starts: dict[str, tuple[str, str]] = {}
    current = 0.0
    for shot in shots:
        shot_starts[shot["shot_number"]] = (_timestamp(current), shot["duration"])
        current += _duration_seconds(shot["duration"])

    cues: list[dict[str, object]] = []
    for line in voice:
        if not line.get("text"):
            continue
        start, duration = shot_starts.get(line.get("shot_number", ""), ("00:00:00.000", "3s"))
        cues.append(
            {
                "start": start,
                "duration": duration,
                "text": _cue_text(line, speaker_labels=speaker_labels),
            }
        )
    return cues


def _cue_text(cue: dict[str, object], *, speaker_labels: bool = True) -> str:
    speaker = str(cue.get("speaker", "")).strip()
    text = str(cue.get("text", "")).strip()
    return f"{speaker}: {text}" if speaker and speaker_labels else text


def _speaker_labels_enabled(project_path: Path) -> bool:
    path = project_path / "manual_generation_plan.json"
    if not path.is_file():
        return True
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return True
    postprocess = value.get("postprocess", {}) if isinstance(value, dict) else {}
    return postprocess.get("subtitle_speaker_labels") is not False if isinstance(postprocess, dict) else True


def _record_subtitle_identity(project_path: Path, output: Path, fmt: str) -> None:
    edit_plan = project_path / "edit_plan.json"
    manifest_path = project_path / "assets" / "exports" / "subtitles.manifest.json"
    try:
        current = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        current = {}
    edit_hash = _file_sha256(edit_plan) if edit_plan.is_file() else ""
    subtitle_input_hash = subtitle_input_sha256(project_path)
    outputs = current.get("outputs", {}) if isinstance(current, dict) else {}
    if not isinstance(current, dict) or current.get("subtitle_input_sha256") != subtitle_input_hash:
        outputs = {}
    if not isinstance(outputs, dict):
        outputs = {}
    try:
        relative = output.resolve().relative_to(project_path.resolve()).as_posix()
    except ValueError:
        relative = str(output.resolve())
    outputs[fmt] = {
        "path": relative,
        "sha256": _file_sha256(output),
    }
    payload = {
        "version": 2,
        "edit_plan_sha256": edit_hash,
        "subtitle_input_sha256": subtitle_input_hash,
        "outputs": outputs,
    }
    atomic_write_text(manifest_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _render_srt(cues: list[dict[str, object]]) -> str:
    blocks: list[str] = []
    for index, cue in enumerate(cues, start=1):
        start = _srt_timestamp(str(cue["start"]))
        end = _srt_timestamp(_add_duration(str(cue["start"]), str(cue["duration"])))
        blocks.append(f"{index}\n{start} --> {end}\n{cue['text']}")
    return "\n\n".join(blocks).strip() + "\n"


def _render_vtt(cues: list[dict[str, object]]) -> str:
    blocks = ["WEBVTT"]
    for cue in cues:
        start = str(cue["start"])
        end = _add_duration(start, str(cue["duration"]))
        blocks.append(f"{start} --> {end}\n{cue['text']}")
    return "\n\n".join(blocks).strip() + "\n"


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
    return float(duration.removesuffix("s"))


def _add_duration(timestamp: str, duration: str) -> str:
    return _timestamp(_timestamp_seconds(timestamp) + _duration_seconds(duration))


def _timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, ms = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _timestamp_seconds(timestamp: str) -> float:
    hours, minutes, rest = timestamp.split(":")
    seconds, milliseconds = rest.split(".")
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(milliseconds) / 1000
    )


def _srt_timestamp(timestamp: str) -> str:
    return timestamp.replace(".", ",")
