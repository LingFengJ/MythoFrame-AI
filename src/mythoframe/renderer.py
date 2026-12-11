"""Deterministic local rough-cut rendering helpers.

The renderer consumes only project-local paths from ``edit_plan.json``.  Every
clip is decoded and normalized before concatenation so provider codec,
resolution, frame-rate, duration, and audio differences cannot leak into the
assembled cut.  The public function intentionally retains its original return
type for CLI, fixture, and worker compatibility.
"""

from __future__ import annotations

import hashlib
import json
import math
from fractions import Fraction
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mythoframe.storage import atomic_copy_file, atomic_write_text
from mythoframe.subtitles import export_subtitles


RENDER_REPORT_VERSION = 3
RENDER_POLICY_VERSION = 4
_TIME_AT_PATTERN = re.compile(r"^\s*at\s+([0-9]+(?:\.[0-9]+)?)s?\s*$", re.IGNORECASE)
_SPEECH_GROUPS = frozenset({"dialogue", "narration"})
_MUSIC_GROUP = "music"
_MUSIC_DUCK_GAIN = 0.25
_MUSIC_DUCK_ATTACK_SECONDS = 0.12
_MUSIC_DUCK_RELEASE_SECONDS = 0.3
_TRUE_PEAK_LIMITER_MARGIN_DB = 0.5
_FADE_TRANSITION_SECONDS = 0.18
_BURN_SUBTITLE_STYLE = (
    # SRT's libass canvas is 384x288: these are script units, not output pixels.
    # At 1080p this keeps captions near the lower safe edge, away from action.
    "FontName=Microsoft YaHei,FontSize=20,PrimaryColour=&H00FFFFFF,"
    "OutlineColour=&H00000000,BorderStyle=1,Outline=1,Shadow=0,"
    "Alignment=2,MarginV=24"
)


def render_input_plan_sha256(edit_plan: dict[str, Any]) -> str:
    """Hash only canonical fields that can change rendered picture or sound.

    Human release review is stored in ``edit_plan.json`` but is evidence about
    an existing output, not a renderer input. A deterministic projection also
    avoids invalidating render evidence for whitespace-only JSON rewrites.
    """

    projection = {
        "clips": edit_plan.get("clips", []),
        "audio": edit_plan.get("audio", {}),
        "subtitles": edit_plan.get("subtitles", []),
    }
    canonical = json.dumps(
        projection,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class RenderSettings:
    """Stable rough-cut output settings.

    ``fit_policy`` is deliberately explicit: ``pad`` preserves the entire
    source frame and letterboxes/pillarboxes it, while ``crop`` fills the
    selected 16:9, 9:16, or 1:1 canvas and removes overflow from the center.
    ``subtitle_mode`` may be ``none``, ``sidecar``, or ``burn_in``.
    """

    width: int = 1280
    height: int = 720
    frame_rate: int = 24
    fit_policy: str = "pad"
    subtitle_mode: str = "sidecar"
    normalize_audio: bool = True
    integrated_loudness_lufs: float = -16.0
    true_peak_db: float = -1.5
    loudness_range_lu: float = 11.0
    native_audio_boundary_fade_seconds: float = 0.0
    native_audio_tail_crossfade_seconds: float = 0.0

    def validate(self) -> None:
        if self.width < 16 or self.height < 16 or self.width % 2 or self.height % 2:
            raise ValueError("Render width and height must be even integers of at least 16 pixels.")
        ratio = self.width / self.height
        valid_aspect = any(
            abs(ratio - expected) <= 0.03
            for expected in (16 / 9, 9 / 16, 1.0)
        )
        if not valid_aspect:
            raise ValueError("The rough-cut renderer requires a 16:9, 9:16, or 1:1 output size.")
        if not 1 <= self.frame_rate <= 120:
            raise ValueError("Render frame_rate must be between 1 and 120 fps.")
        if self.fit_policy not in {"pad", "crop"}:
            raise ValueError("fit_policy must be `pad` or `crop`.")
        if self.subtitle_mode not in {"none", "sidecar", "burn_in"}:
            raise ValueError("subtitle_mode must be `none`, `sidecar`, or `burn_in`.")
        if not 0 <= self.native_audio_boundary_fade_seconds <= 0.5:
            raise ValueError(
                "native_audio_boundary_fade_seconds must be between 0 and 0.5."
            )
        if (
            not math.isfinite(self.native_audio_tail_crossfade_seconds)
            or not 0 <= self.native_audio_tail_crossfade_seconds <= 0.5
        ):
            raise ValueError("native_audio_tail_crossfade_seconds must be finite and between 0 and 0.5.")


def render_settings_for_project(project_path: Path) -> RenderSettings:
    """Derive the exact current renderer policy from project-local planning."""

    values: dict[str, Any] = {}
    manual_plan_path = Path(project_path) / "manual_generation_plan.json"
    if manual_plan_path.is_file():
        value = json.loads(manual_plan_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("manual_generation_plan.json must be an object.")
        postprocess = value.get("postprocess", {})
        if not isinstance(postprocess, dict):
            raise ValueError("manual_generation_plan.json postprocess must be an object.")
        resolution = str(postprocess.get("target_resolution") or "").strip().lower()
        resolution_match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", resolution)
        if resolution_match:
            values["width"] = int(resolution_match.group(1))
            values["height"] = int(resolution_match.group(2))
        aliases = {
            "target_frame_rate": ("frame_rate", int),
            "fit_policy": ("fit_policy", lambda value: str(value).strip().casefold()),
            "subtitle_mode": ("subtitle_mode", lambda value: str(value).strip().casefold()),
            "integrated_loudness_lufs": ("integrated_loudness_lufs", float),
            "true_peak_db": ("true_peak_db", float),
            "loudness_range_lu": ("loudness_range_lu", float),
            "native_audio_boundary_fade_seconds": (
                "native_audio_boundary_fade_seconds",
                float,
            ),
            "native_audio_tail_crossfade_seconds": (
                "native_audio_tail_crossfade_seconds",
                float,
            ),
        }
        for source_key, (settings_key, converter) in aliases.items():
            if source_key in postprocess and postprocess[source_key] is not None:
                values[settings_key] = converter(postprocess[source_key])
        if "normalize_audio" in postprocess:
            if not isinstance(postprocess["normalize_audio"], bool):
                raise ValueError("postprocess.normalize_audio must be a boolean.")
            values["normalize_audio"] = postprocess["normalize_audio"]
    else:
        bible_path = Path(project_path) / "project_bible.json"
        if bible_path.is_file():
            bible = json.loads(bible_path.read_text(encoding="utf-8"))
            if not isinstance(bible, dict):
                raise ValueError("project_bible.json must be an object.")
            generation_policy = bible.get("generation_policy", {})
            is_local_studio = (
                isinstance(generation_policy, dict)
                and str(generation_policy.get("default_mode") or "").strip()
                == "local_studio"
            )
            project = bible.get("project", {})
            if is_local_studio and isinstance(project, dict):
                aspect = str(project.get("aspect_ratio") or "16:9").strip()
                width, height = {
                    "16:9": (1344, 768),
                    "9:16": (768, 1344),
                    "1:1": (768, 768),
                }.get(aspect, (0, 0))
                if width:
                    values["width"] = width
                    values["height"] = height
    settings = RenderSettings(**values)
    settings.validate()
    return settings


def render_settings_identity(settings: RenderSettings) -> dict[str, Any]:
    """Return a normalized, versioned identity for all render-affecting policy."""

    settings.validate()
    identity = {
        "renderer_policy_version": RENDER_POLICY_VERSION,
        "width": settings.width,
        "height": settings.height,
        "frame_rate": settings.frame_rate,
        "fit_policy": settings.fit_policy,
        "subtitle_mode": settings.subtitle_mode,
        "normalize_audio": settings.normalize_audio,
        "integrated_loudness_lufs": settings.integrated_loudness_lufs,
        "true_peak_db": settings.true_peak_db,
        "loudness_range_lu": settings.loudness_range_lu,
        "native_audio_boundary_fade_seconds": settings.native_audio_boundary_fade_seconds,
    }
    # Zero retains the exact legacy policy identity and existing render evidence.
    # An enabled bridge is render-affecting and must bind the requested value.
    if settings.native_audio_tail_crossfade_seconds:
        identity["native_audio_tail_crossfade_seconds"] = settings.native_audio_tail_crossfade_seconds
    return identity


def render_settings_sha256(settings: RenderSettings) -> str:
    canonical = json.dumps(
        render_settings_identity(settings),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class _ClipInput:
    index: int
    shot_number: str
    relative_path: str
    path: Path
    start_seconds: float
    duration_seconds: float
    media: dict[str, Any]
    include_native_audio: bool
    transition_in: str
    transition_out: str
    source_in_seconds: float = 0.0
    native_audio_gain_db: float = 0.0


@dataclass(frozen=True)
class _AudioInput:
    index: int
    group: str
    relative_path: str
    path: Path
    start_seconds: float
    duration_seconds: float
    volume: float
    media: dict[str, Any]


@dataclass(frozen=True)
class _DuckingWindow:
    speech_start_seconds: float
    speech_end_seconds: float
    envelope_start_seconds: float
    envelope_end_seconds: float
    trigger_groups: tuple[str, ...]


def find_ffmpeg(project_path: Path) -> str | None:
    """Find a system, configured, or workspace-local FFmpeg executable."""

    system = shutil.which("ffmpeg")
    if system:
        return system
    configured = os.environ.get("MYTHOFRAME_FFMPEG", "").strip()
    if configured and Path(configured).is_file():
        return configured
    resolved = project_path.resolve()
    root = resolved.parents[1] if resolved.parent.name == "projects" else resolved.parent
    candidates = sorted(
        [
            *(root / ".tools").glob("ffmpeg-*/bin/ffmpeg.exe"),
            *(root / ".tools").glob("ffmpeg-*/bin/ffmpeg"),
        ]
    )
    return str(candidates[-1]) if candidates else None


def find_ffprobe(ffmpeg: str) -> str | None:
    """Find the FFprobe paired with FFmpeg, falling back to ``PATH``."""

    executable = "ffprobe.exe" if Path(ffmpeg).suffix.lower() == ".exe" else "ffprobe"
    sibling = Path(ffmpeg).with_name(executable)
    if sibling.is_file():
        return str(sibling)
    return shutil.which("ffprobe")


def render_rough_cut(
    project_path: Path,
    output_path: Path | None = None,
    *,
    width: int = 1280,
    height: int = 720,
    frame_rate: int = 24,
    fit_policy: str = "pad",
    subtitle_mode: str = "sidecar",
    normalize_audio: bool = True,
    integrated_loudness_lufs: float = -16.0,
    true_peak_db: float = -1.5,
    loudness_range_lu: float = 11.0,
    native_audio_boundary_fade_seconds: float = 0.0,
    native_audio_tail_crossfade_seconds: float = 0.0,
) -> Path:
    """Render ``edit_plan.json`` to a normalized H.264/AAC MP4.

    Clip order and planned durations come from the edit plan.  Short source
    video is freeze-padded and long source video is trimmed.  Native clip audio
    is retained when present; clips without audio receive deterministic silence.
    Project-local dialogue, narration, ambience, music, and SFX assets are
    placed on the timeline and mixed when FFprobe confirms an audio stream.
    Optional native-audio tail bridges overlap real spare outgoing audio with
    incoming audio at hard picture cuts, without moving either clip in time.

    An SRT is written beside the output for ``sidecar`` and ``burn_in`` modes.
    A ``*.render.json`` report records the actual output probe, applied policy,
    audio decisions, loudness target, measured output loudness, and any skipped
    unsupported input.
    """

    ffmpeg = find_ffmpeg(project_path)
    if ffmpeg is None:
        raise RuntimeError("ffmpeg is not installed or not on PATH.")

    settings = RenderSettings(
        width=width,
        height=height,
        frame_rate=frame_rate,
        fit_policy=fit_policy,
        subtitle_mode=subtitle_mode,
        normalize_audio=normalize_audio,
        integrated_loudness_lufs=integrated_loudness_lufs,
        true_peak_db=true_peak_db,
        loudness_range_lu=loudness_range_lu,
        native_audio_boundary_fade_seconds=native_audio_boundary_fade_seconds,
        native_audio_tail_crossfade_seconds=native_audio_tail_crossfade_seconds,
    )
    settings.validate()
    project_path = project_path.resolve()
    edit_plan_path = project_path / "edit_plan.json"
    try:
        edit_plan = json.loads(edit_plan_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise FileNotFoundError(f"Missing edit plan: {edit_plan_path}") from error
    if not isinstance(edit_plan, dict):
        raise ValueError("edit_plan.json must contain a JSON object.")
    raw_clips = edit_plan.get("clips", [])
    if not isinstance(raw_clips, list) or not raw_clips:
        raise ValueError("edit_plan.json has no clips to render.")

    # Resolve every canonical reference before probing or launching FFmpeg.  In
    # addition to producing one useful preflight error, this prevents traversal
    # and symlink escapes from turning the renderer into a filesystem reader.
    resolved_clips: list[tuple[dict[str, Any], str, Path]] = []
    missing_video: list[str] = []
    for position, value in enumerate(raw_clips, start=1):
        if not isinstance(value, dict):
            raise ValueError(f"edit_plan.json clip {position} must be an object.")
        for transition_field in ("transition_in", "transition_out"):
            # Legacy plans predate explicit transition fields and were always
            # rendered as cuts. Preserve that compatibility, but never accept
            # an explicitly requested transition that concat rendering ignores.
            transition = str(value.get(transition_field) or "cut").strip().lower()
            if transition not in {"cut", "fade"}:
                raise ValueError(
                    f"edit_plan.json clip {position} {transition_field} must be `cut` or `fade`."
                )
        relative, source = _resolve_project_media(
            project_path,
            value.get("video_asset"),
            f"clip {position} video_asset",
        )
        resolved_clips.append((value, relative, source))
        if not source.is_file():
            missing_video.append(str(source))

    raw_audio = edit_plan.get("audio", {})
    resolved_audio: list[tuple[str, dict[str, Any], str, Path]] = []
    missing_audio: list[str] = []
    if raw_audio is not None and not isinstance(raw_audio, dict):
        raise ValueError("edit_plan.json audio must be an object when present.")
    if isinstance(raw_audio, dict):
        for group, items in raw_audio.items():
            if items is None:
                continue
            if not isinstance(items, list):
                raise ValueError(f"edit_plan.json audio.{group} must be a list.")
            for position, value in enumerate(items, start=1):
                if not isinstance(value, dict):
                    raise ValueError(f"edit_plan.json audio.{group}[{position}] must be an object.")
                asset = str(value.get("asset", "")).strip()
                if not asset:
                    continue
                relative, source = _resolve_project_media(
                    project_path,
                    asset,
                    f"audio.{group}[{position}] asset",
                )
                resolved_audio.append((str(group), value, relative, source))
                if not source.is_file():
                    missing_audio.append(str(source))

    if missing_video or missing_audio:
        missing = [*missing_video, *missing_audio]
        details = "\n".join(f"- {path}" for path in dict.fromkeys(missing))
        heading = "Missing video assets" if not missing_audio else "Missing video or audio assets"
        raise FileNotFoundError(f"{heading}:\n{details}")

    ffprobe = find_ffprobe(ffmpeg)
    warnings: list[str] = []
    if ffprobe is None:
        warnings.append(
            "FFprobe was unavailable; native and external audio were omitted because stream "
            "presence could not be verified safely."
        )

    clips: list[_ClipInput] = []
    shot_timing: dict[str, tuple[float, float]] = {}
    timeline_position = 0.0
    for index, (value, relative, source) in enumerate(resolved_clips):
        media = _probe_media(ffprobe, source) if ffprobe else {"probe_available": False}
        if media.get("probe_available") and not media.get("has_video"):
            raise ValueError(f"Clip has no video stream: {relative}")
        duration = _planned_duration(value.get("duration"), media, index + 1)
        source_in = value.get("source_in_seconds", 0.0)
        if isinstance(source_in, bool) or not isinstance(source_in, (float, int)) or not math.isfinite(source_in) or source_in < 0:
            raise ValueError("Clip source_in_seconds must be a finite nonnegative number.")
        if source_in:
            available = media.get("video_duration_seconds")
            if not isinstance(available, (float, int)) or source_in + duration > available + 0.001:
                raise ValueError("Reviewed source range exceeds measured video; padding a trimmed take is not allowed.")
        shot_number = str(value.get("shot_number", "")).strip()
        include_native = _as_bool(value.get("include_native_audio"), default=True)
        include_native = bool(include_native and media.get("has_audio", False))
        clips.append(
            _ClipInput(
                index=index,
                shot_number=shot_number,
                relative_path=relative,
                path=source,
                start_seconds=timeline_position,
                duration_seconds=duration,
                media=media,
                include_native_audio=include_native,
                transition_in=str(value.get("transition_in") or "cut").strip().lower(),
                transition_out=str(value.get("transition_out") or "cut").strip().lower(),
                source_in_seconds=float(source_in),
                native_audio_gain_db=_native_gain_db(value.get("native_audio_gain_db", 0.0)),
            )
        )
        if shot_number:
            shot_timing[shot_number] = (timeline_position, duration)
        timeline_position += duration
    total_duration = timeline_position

    audio_inputs: list[_AudioInput] = []
    for group, value, relative, source in resolved_audio:
        media = _probe_media(ffprobe, source) if ffprobe else {"probe_available": False}
        if not media.get("has_audio", False):
            warnings.append(f"Skipped {relative}: no verified audio stream.")
            continue
        start, duration = _audio_placement(value, shot_timing, total_duration)
        if start >= total_duration or duration <= 0:
            warnings.append(f"Skipped {relative}: its planned placement is outside the cut.")
            continue
        duration = min(duration, total_duration - start)
        audio_inputs.append(
            _AudioInput(
                index=len(clips) + len(audio_inputs),
                group=group,
                relative_path=relative,
                path=source,
                start_seconds=start,
                duration_seconds=duration,
                volume=_audio_volume(value.get("volume"), group),
                media=media,
            )
        )

    ducking_windows = _music_ducking_windows(audio_inputs, total_duration)
    music_layer_count = sum(
        item.group.strip().casefold() == _MUSIC_GROUP for item in audio_inputs
    )
    speech_layer_count = sum(
        item.group.strip().casefold() in _SPEECH_GROUPS for item in audio_inputs
    )
    ducked_music_layer_count = sum(
        _music_layer_uses_ducking(item, ducking_windows) for item in audio_inputs
    )
    ducking_applied = bool(ducked_music_layer_count)

    output = output_path or (project_path / "assets" / "exports" / "rough_cut.mp4")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    subtitle_path: Path | None = None
    burn_subtitles = False
    if settings.subtitle_mode != "none":
        subtitle_path = output.with_suffix(".srt")
        export_subtitles(project_path, fmt="srt", output_path=subtitle_path)
        burn_subtitles = settings.subtitle_mode == "burn_in" and bool(
            subtitle_path.read_text(encoding="utf-8").strip()
        )
        if settings.subtitle_mode == "burn_in" and not burn_subtitles:
            warnings.append("Subtitle burn-in was requested, but the edit plan contains no subtitle cues.")

    filter_graph = _filter_graph(
        clips,
        audio_inputs,
        total_duration,
        settings,
        subtitle_path if burn_subtitles else None,
        ducking_windows if ducking_applied else [],
    )
    audible_layers = any(item.include_native_audio for item in clips) or bool(audio_inputs)
    if settings.normalize_audio and not audible_layers:
        warnings.append(
            "Loudness normalization was skipped because every mapped audio layer is deterministic silence."
        )
    temporary_output = output.with_name(f".{output.stem}.rendering{output.suffix}")
    command: list[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    for clip in clips:
        command.extend(["-i", str(clip.path)])
    for item in audio_inputs:
        command.extend(["-i", str(item.path)])
    command.extend(
        [
            "-filter_complex",
            filter_graph,
            "-map",
            "[outv]",
            "-map",
            "[outa]",
            "-t",
            _number(total_duration),
            "-r",
            str(settings.frame_rate),
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-map_metadata",
            "-1",
            "-metadata",
            "creation_time=1970-01-01T00:00:00Z",
            "-movflags",
            "+faststart",
            str(temporary_output),
        ]
    )

    timeout = max(120, min(1800, math.ceil(total_duration * 12)))
    loudness_measurement: dict[str, Any]
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
            raise RuntimeError("FFmpeg completed without producing a non-empty rough cut.")
        output_media = _probe_media(ffprobe, temporary_output) if ffprobe else {
            "probe_available": False,
            "bytes": temporary_output.stat().st_size,
        }
        loudness_measurement = _measure_output_loudness(
            ffmpeg,
            temporary_output,
            settings,
            has_audio=(
                bool(output_media.get("has_audio"))
                if output_media.get("probe_available")
                else None
            ),
            timeout=max(60, min(900, math.ceil(total_duration * 6))),
        )
        _validate_output(output_media, settings, total_duration)
        atomic_copy_file(temporary_output, output)
    except subprocess.CalledProcessError as error:
        detail = _error_tail(error.stderr or error.stdout or "")
        hint = (
            " Subtitle burn-in requires an FFmpeg build with the subtitles/libass filter; "
            "retry with subtitle_mode='sidecar'."
            if burn_subtitles
            else ""
        )
        raise RuntimeError(f"FFmpeg rough-cut render failed: {detail}{hint}") from error
    finally:
        temporary_output.unlink(missing_ok=True)

    report_path = output.with_suffix(".render.json")
    report = {
        "version": RENDER_REPORT_VERSION,
        "status": "complete",
        "output": _display_path(project_path, output),
        "output_sha256": _file_sha256(output),
        "input_identity": {
            "edit_plan_sha256": render_input_plan_sha256(edit_plan),
            "render_settings": render_settings_identity(settings),
            "render_settings_sha256": render_settings_sha256(settings),
            "clips": [
                {"path": item.relative_path, "sha256": _file_sha256(item.path)}
                for item in clips
            ],
            "external_audio": [
                {"path": item.relative_path, "sha256": _file_sha256(item.path)}
                for item in audio_inputs
            ],
        },
        "settings": {
            "width": settings.width,
            "height": settings.height,
            "aspect_ratio": (
                "1:1" if settings.width == settings.height
                else "9:16" if settings.height > settings.width
                else "16:9"
            ),
            "frame_rate": settings.frame_rate,
            "fit_policy": settings.fit_policy,
            "video_codec": "libx264",
            "pixel_format": "yuv420p",
            "audio_codec": "aac",
            "audio_sample_rate": 48000,
            "native_audio_boundary_fade_seconds": settings.native_audio_boundary_fade_seconds,
            "native_audio_tail_crossfade_seconds": settings.native_audio_tail_crossfade_seconds,
            "subtitle_mode": settings.subtitle_mode,
            "normalize_audio": settings.normalize_audio,
            "integrated_loudness_lufs": settings.integrated_loudness_lufs,
            "true_peak_db": settings.true_peak_db,
            "loudness_range_lu": settings.loudness_range_lu,
        },
        "timeline": {
            "clip_count": len(clips),
            "planned_duration_seconds": total_duration,
            "duration_policy": "trim_long_freeze_pad_short",
        },
        "clips": [
            {
                "shot_number": item.shot_number,
                "path": item.relative_path,
                "start_seconds": item.start_seconds,
                "planned_duration_seconds": item.duration_seconds,
                "source_in_seconds": item.source_in_seconds,
                "native_audio_mapped": item.include_native_audio,
                "native_audio_gain_db": item.native_audio_gain_db,
                "source": item.media,
            }
            for item in clips
        ],
        "audio": {
            "native_tail_crossfades": {
                "requested_seconds": settings.native_audio_tail_crossfade_seconds,
                "method": "real_outgoing_audio_handle_over_fixed_picture_cut",
                "timeline_shift_seconds": 0.0,
                "boundaries": [
                    {
                        "outgoing_shot_number": clips[position].shot_number,
                        "incoming_shot_number": clips[position + 1].shot_number,
                        "start_seconds": clips[position + 1].start_seconds,
                        "duration_seconds": overlap,
                        "outgoing_audio_duration_seconds": clips[position].media["audio_duration_seconds"],
                    }
                    for position, overlap in _native_audio_tail_overlaps(clips, settings).items()
                ],
            },
            "external_layers": [
                {
                    "group": item.group,
                    "path": item.relative_path,
                    "start_seconds": item.start_seconds,
                    "planned_duration_seconds": item.duration_seconds,
                    "volume": item.volume,
                    "music_ducking_applied": bool(
                        _music_layer_uses_ducking(item, ducking_windows)
                    ),
                }
                for item in audio_inputs
            ],
            "music_ducking": {
                "applied": ducking_applied,
                "method": "deterministic_timeline_volume_envelope",
                "trigger_scope": "external_dialogue_and_narration_only",
                "trigger_groups": sorted(_SPEECH_GROUPS),
                "target_group": _MUSIC_GROUP,
                "music_layer_count": music_layer_count,
                "ducked_music_layer_count": ducked_music_layer_count,
                "speech_layer_count": speech_layer_count,
                "duck_gain": _MUSIC_DUCK_GAIN,
                "attenuation_db": round(20 * math.log10(_MUSIC_DUCK_GAIN), 3),
                "attack_seconds": _MUSIC_DUCK_ATTACK_SECONDS,
                "release_seconds": _MUSIC_DUCK_RELEASE_SECONDS,
                "processing_order": "before_final_mix_and_loudness_normalization",
                "reason": (
                    "speech_timeline_envelope_applied_to_music"
                    if ducking_applied
                    else (
                        "no_external_music"
                        if not music_layer_count
                        else (
                            "no_external_dialogue_or_narration"
                            if not speech_layer_count
                            else "no_music_speech_timeline_overlap"
                        )
                    )
                ),
                "windows": [
                    {
                        "speech_start_seconds": item.speech_start_seconds,
                        "speech_end_seconds": item.speech_end_seconds,
                        "envelope_start_seconds": item.envelope_start_seconds,
                        "envelope_end_seconds": item.envelope_end_seconds,
                        "trigger_groups": list(item.trigger_groups),
                    }
                    for item in ducking_windows
                ],
            },
            "normalization": (
                {
                    "filter": "loudnorm",
                    "integrated_loudness_lufs": settings.integrated_loudness_lufs,
                    "true_peak_db": settings.true_peak_db,
                    "loudness_range_lu": settings.loudness_range_lu,
                    "mode": "single_pass_rough_cut_with_safety_limiter",
                    "safety_limiter": {
                        "filter": "alimiter",
                        "pre_codec_ceiling_db": (
                            settings.true_peak_db - _TRUE_PEAK_LIMITER_MARGIN_DB
                        ),
                        "margin_db": _TRUE_PEAK_LIMITER_MARGIN_DB,
                    },
                }
                if settings.normalize_audio and audible_layers
                else (
                    {
                        "filter": "alimiter",
                        "peak_limit": 0.95,
                        "reason": "all_mapped_layers_are_silent",
                    }
                    if settings.normalize_audio
                    else {"filter": "alimiter", "peak_limit": 0.95}
                )
            ),
            "loudness_measurement": loudness_measurement,
        },
        "subtitles": {
            "requested_mode": settings.subtitle_mode,
            "burned_in": burn_subtitles,
            "sidecar": _display_path(project_path, subtitle_path) if subtitle_path else None,
            "force_style": _BURN_SUBTITLE_STYLE if burn_subtitles else None,
        },
        "output_probe": output_media,
        "warnings": warnings,
    }
    atomic_write_text(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return output


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_project_media(project_path: Path, value: object, field: str) -> tuple[str, Path]:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"{field} must be a project-relative media path.")
    relative = Path(raw.replace("\\", "/"))
    if relative.is_absolute() or relative.drive:
        raise ValueError(f"{field} must be a project-relative media path.")
    resolved = (project_path / relative).resolve()
    try:
        portable = resolved.relative_to(project_path).as_posix()
    except ValueError as error:
        raise ValueError(f"{field} escapes the project directory.") from error
    return portable, resolved


def _planned_duration(value: object, media: dict[str, Any], position: int) -> float:
    if value not in (None, ""):
        duration = _seconds(value, f"clip {position} duration")
    else:
        source_duration = media.get("duration_seconds")
        if not isinstance(source_duration, (int, float)) or source_duration <= 0:
            raise ValueError(
                f"edit_plan.json clip {position} needs a positive planned duration when "
                "its source duration cannot be probed."
            )
        duration = float(source_duration)
    if duration > 3600:
        raise ValueError(f"clip {position} duration exceeds the one-hour rough-cut safety limit.")
    return duration


def _audio_placement(
    value: dict[str, Any],
    shot_timing: dict[str, tuple[float, float]],
    total_duration: float,
) -> tuple[float, float]:
    shot = str(value.get("shot_number", "")).strip()
    shot_start, shot_duration = shot_timing.get(shot, (0.0, total_duration))
    explicit_start = value.get("start")
    if explicit_start not in (None, ""):
        start = _seconds(explicit_start, "audio start", allow_timestamp=True, allow_zero=True)
    else:
        start = shot_start
        timing = str(value.get("timing", "")).strip()
        match = _TIME_AT_PATTERN.match(timing)
        if match:
            start += float(match.group(1))
    duration_value = value.get("duration")
    if duration_value not in (None, ""):
        duration = _seconds(duration_value, "audio duration")
    elif shot:
        duration = max(0.0, shot_start + shot_duration - start)
    else:
        duration = max(0.0, total_duration - start)
    return start, duration


def _audio_volume(value: object, group: str) -> float:
    defaults = {
        "dialogue": 1.0,
        "narration": 1.0,
        "ambience": 0.35,
        "music": 0.25,
        "sound_effects": 0.65,
        "sfx": 0.65,
    }
    if value in (None, ""):
        return defaults.get(group.casefold(), 1.0)
    try:
        volume = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid audio volume: {value!r}") from error
    if not 0 <= volume <= 4:
        raise ValueError("Audio volume must be between 0 and 4.")
    return volume


def _music_ducking_windows(
    audio: list[_AudioInput], total_duration: float
) -> list[_DuckingWindow]:
    """Build a stable envelope from explicit external speech placements.

    Nearby speech placements are merged whenever their attack/release envelopes
    would overlap.  This avoids order-dependent multiplication of volume
    expressions and keeps the gain floor fixed even when dialogue and narration
    overlap.
    """

    speech = sorted(
        (
            max(0.0, item.start_seconds),
            min(total_duration, item.start_seconds + item.duration_seconds),
            item.group.strip().casefold(),
        )
        for item in audio
        if item.group.strip().casefold() in _SPEECH_GROUPS
        and item.duration_seconds > 0
        and item.start_seconds < total_duration
    )
    if not speech:
        return []

    merged: list[tuple[float, float, set[str]]] = []
    for start, end, group in speech:
        if end <= start:
            continue
        if not merged:
            merged.append((start, end, {group}))
            continue
        previous_start, previous_end, previous_groups = merged[-1]
        previous_envelope_end = min(
            total_duration, previous_end + _MUSIC_DUCK_RELEASE_SECONDS
        )
        envelope_start = max(0.0, start - _MUSIC_DUCK_ATTACK_SECONDS)
        if envelope_start <= previous_envelope_end:
            merged[-1] = (
                previous_start,
                max(previous_end, end),
                previous_groups | {group},
            )
        else:
            merged.append((start, end, {group}))

    return [
        _DuckingWindow(
            speech_start_seconds=round(start, 6),
            speech_end_seconds=round(end, 6),
            envelope_start_seconds=round(
                max(0.0, start - _MUSIC_DUCK_ATTACK_SECONDS), 6
            ),
            envelope_end_seconds=round(
                min(total_duration, end + _MUSIC_DUCK_RELEASE_SECONDS), 6
            ),
            trigger_groups=tuple(sorted(groups)),
        )
        for start, end, groups in merged
    ]


def _music_ducking_expression(windows: list[_DuckingWindow]) -> str:
    """Return one deterministic piecewise gain expression for FFmpeg."""

    expression = "1"
    gain = _number(_MUSIC_DUCK_GAIN)
    for item in reversed(windows):
        speech_start = _number(item.speech_start_seconds)
        speech_end = _number(item.speech_end_seconds)
        envelope_start = _number(item.envelope_start_seconds)
        envelope_end = _number(item.envelope_end_seconds)
        branch = expression
        if item.envelope_end_seconds > item.speech_end_seconds:
            release_duration = _number(
                item.envelope_end_seconds - item.speech_end_seconds
            )
            branch = (
                f"if(between(t,{speech_end},{envelope_end}),"
                f"{gain}+(1-{gain})*(t-{speech_end})/{release_duration},{branch})"
            )
        branch = f"if(between(t,{speech_start},{speech_end}),{gain},{branch})"
        if item.speech_start_seconds > item.envelope_start_seconds:
            attack_duration = _number(
                item.speech_start_seconds - item.envelope_start_seconds
            )
            branch = (
                f"if(between(t,{envelope_start},{speech_start}),"
                f"1-(1-{gain})*(t-{envelope_start})/{attack_duration},{branch})"
            )
        expression = branch
    return expression


def _music_layer_uses_ducking(
    item: _AudioInput, windows: list[_DuckingWindow]
) -> bool:
    if item.group.strip().casefold() != _MUSIC_GROUP:
        return False
    layer_start = item.start_seconds
    layer_end = item.start_seconds + item.duration_seconds
    return any(
        layer_start < window.envelope_end_seconds
        and layer_end > window.envelope_start_seconds
        for window in windows
    )


def _native_gain_db(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not -24 <= value <= 12:
        raise ValueError("native_audio_gain_db must be finite and between -24 and 12 dB.")
    return float(value)


def _native_audio_tail_overlaps(
    clips: list[_ClipInput], settings: RenderSettings,
) -> dict[int, float]:
    """Use verified audio-stream handles, never container/video duration or padding.

    Keys identify the outgoing clip's position. Both sides must retain native
    sound and request a hard picture cut. No clip's start or duration changes.
    """
    requested = settings.native_audio_tail_crossfade_seconds
    if requested <= 0:
        return {}
    overlaps: dict[int, float] = {}
    for position, (outgoing, incoming) in enumerate(zip(clips, clips[1:])):
        if (
            not outgoing.include_native_audio or not incoming.include_native_audio
            or outgoing.transition_out != "cut" or incoming.transition_in != "cut"
        ):
            continue
        try:
            audio_duration = float(outgoing.media.get("audio_duration_seconds"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(audio_duration):
            continue
        overlap = min(requested, audio_duration - outgoing.source_in_seconds - outgoing.duration_seconds, incoming.duration_seconds)
        if overlap >= 1 / 48000:
            overlaps[position] = overlap
    return overlaps


def _filter_graph(
    clips: list[_ClipInput],
    audio: list[_AudioInput],
    total_duration: float,
    settings: RenderSettings,
    subtitle_path: Path | None,
    ducking_windows: list[_DuckingWindow] | None = None,
) -> str:
    filters: list[str] = []
    video_fit = (
        f"scale=w={settings.width}:h={settings.height}:force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
        f"pad={settings.width}:{settings.height}:(ow-iw)/2:(oh-ih)/2:color=black"
        if settings.fit_policy == "pad"
        else (
            f"scale=w={settings.width}:h={settings.height}:force_original_aspect_ratio=increase,"
            f"crop={settings.width}:{settings.height}"
        )
    )
    concat_inputs: list[str] = []
    tail_labels: list[str] = []
    tail_overlaps = _native_audio_tail_overlaps(clips, settings)
    for position, item in enumerate(clips):
        duration = _number(item.duration_seconds)
        source_start = f"start={_number(item.source_in_seconds)}:" if item.source_in_seconds else ""
        picture_fades = ""
        fade_duration = min(_FADE_TRANSITION_SECONDS, item.duration_seconds / 4)
        if item.transition_in == "fade":
            picture_fades += f"fade=t=in:st=0:d={_number(fade_duration)},"
        if item.transition_out == "fade":
            picture_fades += (
                f"fade=t=out:st={_number(item.duration_seconds - fade_duration)}:"
                f"d={_number(fade_duration)},"
            )
        filters.append(
            f"[{item.index}:v:0]trim={source_start}duration={duration},setpts=PTS-STARTPTS,{video_fit},"
            f"setsar=1,fps={settings.frame_rate},"
            f"tpad=stop_mode=clone:stop_duration={duration},trim=duration={duration},"
            f"{picture_fades}format=yuv420p[v{item.index}]"
        )
        if item.include_native_audio:
            # Apply the same per-take gain to main sound and its real tail;
            # gain must never jump back to unity at an audio bridge.
            gain_filter = f"volume={_number(item.native_audio_gain_db)}dB," if item.native_audio_gain_db else ""
            configured_fade = settings.native_audio_boundary_fade_seconds
            fade_in = max(configured_fade, _FADE_TRANSITION_SECONDS if item.transition_in == "fade" else 0.0)
            fade_out = max(configured_fade, _FADE_TRANSITION_SECONDS if item.transition_out == "fade" else 0.0)
            fade_in = min(fade_in, item.duration_seconds / 4)
            fade_out = min(fade_out, item.duration_seconds / 4)
            incoming_overlap = tail_overlaps.get(position - 1, 0.0)
            outgoing_overlap = tail_overlaps.get(position, 0.0)
            if incoming_overlap:
                fade_in = incoming_overlap
            if outgoing_overlap:
                # Keep the outgoing base continuous into its real tail. The
                # matching incoming fade starts at the unchanged picture cut.
                fade_out = 0.0
            audio_source = f"[{item.index}:a:0]"
            if outgoing_overlap:
                filters.append(f"{audio_source}asplit=2[maina{item.index}][tailraw{item.index}]")
                audio_source = f"[maina{item.index}]"
                overlap = _number(outgoing_overlap)
                delay_samples = round((item.start_seconds + item.duration_seconds) * 48000)
                filters.append(
                    f"[tailraw{item.index}]atrim=start={_number(item.source_in_seconds + item.duration_seconds)}:duration={overlap},"
                    "asetpts=PTS-STARTPTS,aresample=48000,"
                    "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                    f"{gain_filter}"
                    f"afade=t=out:st=0:d={overlap},adelay={delay_samples}S:all=1,"
                    # Rebase the delayed samples explicitly. Some FFmpeg builds
                    # retain trimmed-input timestamp offsets through adelay;
                    # a later atrim would otherwise discard the leading delay.
                    "asetpts=N/SR/TB,"
                    f"apad=whole_dur={_number(total_duration)},"
                    f"atrim=duration={_number(total_duration)}[taila{item.index}]"
                )
                tail_labels.append(f"[taila{item.index}]")
            boundary_filters = ""
            if fade_in > 0:
                boundary_filters += f"afade=t=in:st=0:d={_number(fade_in)},"
            if fade_out > 0:
                boundary_filters += (
                    f"afade=t=out:st={_number(item.duration_seconds - fade_out)}:"
                    f"d={_number(fade_out)},"
                )
            filters.append(
                f"{audio_source}atrim={source_start}duration={duration},asetpts=PTS-STARTPTS,"
                "aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
                f"channel_layouts=stereo,{gain_filter}{boundary_filters}apad=whole_dur={duration},"
                f"atrim=duration={duration}[a{item.index}]"
            )
        else:
            filters.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=duration={duration},asetpts=PTS-STARTPTS[a{item.index}]"
            )
        concat_inputs.extend([f"[v{item.index}]", f"[a{item.index}]"])
    filters.append(
        "".join(concat_inputs)
        + f"concat=n={len(clips)}:v=1:a=1[basev][basea]"
    )

    external_labels: list[str] = []
    ducking_expression = _music_ducking_expression(ducking_windows or [])
    for position, item in enumerate(audio):
        duration = _number(item.duration_seconds)
        delay_ms = round(item.start_seconds * 1000)
        label = f"exta{position}"
        should_duck = bool(
            ducking_expression
            and _music_layer_uses_ducking(item, ducking_windows or [])
        )
        prepared_label = f"{label}base" if should_duck else label
        filters.append(
            f"[{item.index}:a:0]atrim=duration={duration},asetpts=PTS-STARTPTS,"
            "aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
            f"channel_layouts=stereo,volume={_number(item.volume)},"
            f"adelay={delay_ms}:all=1,apad=whole_dur={_number(total_duration)},"
            f"atrim=duration={_number(total_duration)}[{prepared_label}]"
        )
        if should_duck:
            filters.append(
                f"[{prepared_label}]volume='{ducking_expression}':eval=frame[{label}]"
            )
        external_labels.append(f"[{label}]")

    video_source = "[basev]"
    if subtitle_path is not None:
        filters.append(
            f"[basev]subtitles=filename='{_escape_filter_path(subtitle_path)}':"
            f"charenc=UTF-8:force_style='{_BURN_SUBTITLE_STYLE}'[outv]"
        )
        video_source = ""
    if video_source:
        filters.append("[basev]null[outv]")

    mixed_labels = tail_labels + external_labels
    audio_sources = "[basea]" + "".join(mixed_labels)
    if mixed_labels:
        filters.append(
            f"{audio_sources}amix=inputs={1 + len(mixed_labels)}:"
            "duration=first:dropout_transition=0:normalize=0[mixeda]"
        )
        audio_source = "[mixeda]"
    else:
        audio_source = "[basea]"
    audible_layers = any(item.include_native_audio for item in clips) or bool(audio)
    if settings.normalize_audio and audible_layers:
        limiter_limit = 10 ** (
            (settings.true_peak_db - _TRUE_PEAK_LIMITER_MARGIN_DB) / 20
        )
        filters.append(
            f"{audio_source}loudnorm=I={_number(settings.integrated_loudness_lufs)}:"
            f"LRA={_number(settings.loudness_range_lu)}:TP={_number(settings.true_peak_db)},"
            f"alimiter=limit={_number(limiter_limit)}:level=false,"
            f"aresample=48000,atrim=duration={_number(total_duration)}[outa]"
        )
    else:
        filters.append(
            f"{audio_source}alimiter=limit=0.95,"
            f"atrim=duration={_number(total_duration)}[outa]"
        )
    return ";".join(filters)


def _probe_media(ffprobe: str | None, path: Path) -> dict[str, Any]:
    if ffprobe is None:
        return {"probe_available": False, "bytes": path.stat().st_size}
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,sample_rate,channel_layout,duration,avg_frame_rate:format=duration",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        payload = json.loads(result.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as error:
        raise ValueError(f"Could not inspect media file {path.name}: {error}") from error
    streams = payload.get("streams", []) if isinstance(payload, dict) else []
    video = next(
        (item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"),
        None,
    )
    audio = next(
        (item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"),
        None,
    )
    duration: float | None = None
    raw_duration = payload.get("format", {}).get("duration") if isinstance(payload, dict) else None
    try:
        duration = float(raw_duration) if raw_duration is not None else None
    except (TypeError, ValueError):
        duration = None
    try:
        audio_duration = float(audio["duration"]) if audio else None
        if audio_duration is not None and (not math.isfinite(audio_duration) or audio_duration < 0):
            audio_duration = None
    except (KeyError, TypeError, ValueError):
        audio_duration = None
    try:
        frame_rate = float(Fraction(str(video.get("avg_frame_rate") or "0"))) if video else None
    except (ValueError, ZeroDivisionError):
        frame_rate = None
    return {
        "probe_available": True,
        "bytes": path.stat().st_size,
        "duration_seconds": duration,
        "has_video": video is not None,
        "video_duration_seconds": _finite_stream_duration(video),
        "frame_rate": frame_rate,
        "video_codec": video.get("codec_name") if video else None,
        "width": video.get("width") if video else None,
        "height": video.get("height") if video else None,
        "has_audio": audio is not None,
        "audio_codec": audio.get("codec_name") if audio else None,
        "audio_duration_seconds": audio_duration,
        "audio_sample_rate": int(audio["sample_rate"])
        if audio and str(audio.get("sample_rate", "")).isdigit()
        else None,
        "audio_channel_layout": audio.get("channel_layout") if audio else None,
    }


def _finite_stream_duration(stream: dict[str, Any] | None) -> float | None:
    try:
        value = float(stream["duration"]) if stream else None
    except (TypeError, ValueError, KeyError):
        return None
    return value if value is not None and math.isfinite(value) and value >= 0 else None


def _measure_output_loudness(
    ffmpeg: str,
    path: Path,
    settings: RenderSettings,
    *,
    has_audio: bool | None,
    timeout: int,
) -> dict[str, Any]:
    """Measure the encoded output without modifying it.

    FFmpeg's ``loudnorm`` JSON reports the input measurements for the file fed
    into the analysis pass.  Those ``input_*`` values therefore describe the
    already-rendered MP4, while the configured normalization targets remain
    separately recorded in the report.
    """

    method = "ffmpeg_loudnorm_analysis"
    if has_audio is False:
        return {
            "status": "no_audio",
            "method": method,
            "integrated_loudness_lufs": None,
            "true_peak_db": None,
            "loudness_range_lu": None,
        }

    command = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "info",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-af",
        (
            f"loudnorm=I={_number(settings.integrated_loudness_lufs)}:"
            f"LRA={_number(settings.loudness_range_lu)}:"
            f"TP={_number(settings.true_peak_db)}:print_format=json"
        ),
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr or error.stdout or ""
        if _ffmpeg_reports_no_audio(detail):
            return {
                "status": "no_audio",
                "method": method,
                "integrated_loudness_lufs": None,
                "true_peak_db": None,
                "loudness_range_lu": None,
            }
        raise RuntimeError(
            f"FFmpeg post-render loudness analysis failed: {_error_tail(detail)}"
        ) from error

    payload = _loudnorm_payload(result.stderr or result.stdout or "")
    integrated = _finite_measurement(payload.get("input_i"))
    true_peak = _finite_measurement(payload.get("input_tp"))
    loudness_range = _finite_measurement(payload.get("input_lra"))
    if integrated is None and true_peak is None and _loudnorm_reports_silence(payload):
        return {
            "status": "silent",
            "method": method,
            "integrated_loudness_lufs": None,
            "true_peak_db": None,
            "loudness_range_lu": loudness_range,
        }
    if integrated is None or true_peak is None:
        raise RuntimeError(
            "FFmpeg post-render loudness analysis did not return finite integrated "
            "LUFS and true-peak measurements."
        )
    return {
        "status": "measured",
        "method": method,
        "integrated_loudness_lufs": integrated,
        "true_peak_db": true_peak,
        "loudness_range_lu": loudness_range,
    }


def _loudnorm_payload(value: str) -> dict[str, Any]:
    matches = re.findall(r"\{\s*\"input_i\".*?\}", value, flags=re.DOTALL)
    for raw in reversed(matches):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    raise RuntimeError("FFmpeg post-render loudness analysis returned no JSON measurement.")


def _finite_measurement(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return round(result, 3) if math.isfinite(result) else None


def _loudnorm_reports_silence(payload: dict[str, Any]) -> bool:
    values = (payload.get("input_i"), payload.get("input_tp"))
    return all(str(value or "").strip().casefold() in {"-inf", "-infinity"} for value in values)


def _ffmpeg_reports_no_audio(value: str) -> bool:
    lowered = value.casefold()
    return any(
        marker in lowered
        for marker in (
            "matches no streams",
            "does not contain any stream",
            "stream specifier ':a",
            "stream specifier 'a",
        )
    )


def _validate_output(
    media: dict[str, Any], settings: RenderSettings, total_duration: float
) -> None:
    if not media.get("probe_available"):
        return
    if not media.get("has_video"):
        raise RuntimeError("Rendered rough cut has no video stream.")
    if media.get("width") != settings.width or media.get("height") != settings.height:
        raise RuntimeError(
            "Rendered rough cut has unexpected dimensions: "
            f"{media.get('width')}x{media.get('height')}."
        )
    if not media.get("has_audio"):
        raise RuntimeError("Rendered rough cut has no audio stream (silence should still be mapped).")
    actual_duration = media.get("duration_seconds")
    tolerance = max(0.15, 2 / settings.frame_rate)
    if isinstance(actual_duration, (int, float)) and abs(actual_duration - total_duration) > tolerance:
        raise RuntimeError(
            "Rendered rough cut duration differs from the planned timeline "
            f"({actual_duration:.3f}s actual, {total_duration:.3f}s planned)."
        )


def _seconds(
    value: object,
    field: str,
    *,
    allow_timestamp: bool = False,
    allow_zero: bool = False,
) -> float:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result = float(value)
        else:
            text = str(value).strip()
            if allow_timestamp and ":" in text:
                parts = text.split(":")
                if len(parts) != 3:
                    raise ValueError
                result = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
            else:
                result = float(text.removesuffix("s").strip())
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid {field}: {value!r}") from error
    if not math.isfinite(result) or result < 0 or (not allow_zero and result == 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{field} must be a finite {qualifier} duration.")
    return result


def _as_bool(value: object, *, default: bool) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.casefold() in {"true", "yes", "1"}:
        return True
    if isinstance(value, str) and value.casefold() in {"false", "no", "0"}:
        return False
    raise ValueError(f"Expected a boolean value, got {value!r}.")


def _number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _escape_filter_path(path: Path) -> str:
    # FFmpeg filter syntax parses ':' and quote characters even though Python
    # bypasses the shell.  Forward slashes also keep Windows paths predictable.
    value = path.resolve().as_posix()
    return (
        value.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _display_path(project_path: Path, path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(project_path).as_posix()
    except ValueError:
        return path.name


def _error_tail(value: str, limit: int = 2000) -> str:
    compact = value.strip()
    return compact[-limit:] if compact else "unknown FFmpeg error"
