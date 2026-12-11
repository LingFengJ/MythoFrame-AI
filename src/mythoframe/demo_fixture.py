"""Deterministic, offline two-shot production used by tests and onboarding."""

from __future__ import annotations

import csv
import json
import math
import struct
import subprocess
import wave
import zlib
from io import StringIO
from pathlib import Path

from mythoframe.media import import_asset, list_asset_candidates, set_asset_status
from mythoframe.project import ProjectSpec, init_project, project_dir
from mythoframe.renderer import find_ffmpeg, render_rough_cut
from mythoframe.storage import atomic_write_bytes, atomic_write_text, project_lock
from mythoframe.timeline import write_draft_edit_plan


FIXTURE_TITLE = "Demo: Lantern Crossing"
FIXTURE_RUNTIME = "8 seconds"
FIXTURE_SHOTS = (1, 2)


def init_demo_fixture(root: Path, slug: str = "demo-lantern", *, force: bool = False) -> Path:
    """Create a complete two-shot canonical plan without making network calls."""

    existing = project_dir(root, slug)
    if not force and _fixture_seeded(existing):
        return existing
    spec = ProjectSpec(
        slug=slug,
        title=FIXTURE_TITLE,
        aspect_ratio="16:9",
        runtime=FIXTURE_RUNTIME,
        source_type="original_demo_fixture",
    )
    init_project(root, spec, force=force)
    path = project_dir(root, slug)
    with project_lock(path):
        _write_fixture_files(path, slug, force=force)
        write_draft_edit_plan(path)
    return path


def create_fixture_image(project_path: Path, shot: int, *, job_id: str) -> dict[str, object]:
    _require_shot(shot)
    candidate_id = f"fixture-shot-{shot:03d}-image"
    existing = _candidate(project_path, candidate_id)
    if existing is not None and (project_path / str(existing["path"])).exists():
        return _asset_output(existing)

    inbox = _job_inbox(project_path, job_id)
    source = inbox / f"shot_{shot:03d}.png"
    atomic_write_bytes(source, _png_bytes(640, 360, shot))
    imported = import_asset(
        project_path,
        source,
        "storyboard",
        candidate_id=candidate_id,
        provider="demo_fixture",
        request_id=job_id,
        notes="Deterministic offline fixture image; no network call.",
        shot=shot,
        force=True,
    )
    return {
        "candidate_id": imported.candidate_id,
        "path": imported.destination.relative_to(project_path).as_posix(),
        "shot_number": shot,
        "asset_type": "storyboard",
    }


def create_fixture_video(project_path: Path, shot: int, *, job_id: str) -> dict[str, object]:
    _require_shot(shot)
    candidate_id = f"fixture-shot-{shot:03d}-video"
    existing = _candidate(project_path, candidate_id)
    if existing is not None and (project_path / str(existing["path"])).exists():
        return _asset_output(existing)

    image = _selected_candidate(project_path, "storyboard", shot)
    if image is None:
        raise ValueError(f"Select a storyboard candidate for shot {shot} first.")
    source_image = project_path / str(image["path"])
    ffmpeg = find_ffmpeg(project_path)
    if ffmpeg is None:
        raise RuntimeError(
            "ffmpeg is required to create the deterministic playable fixture clips. "
            "Install ffmpeg and retry this job."
        )

    inbox = _job_inbox(project_path, job_id)
    source = inbox / f"shot_{shot:03d}.mp4"
    duration = "4.0"
    motion = (
        "scale=672:378,crop=640:360:x='min(32,t*8)':y=9"
        if shot == 1
        else "scale=672:378,crop=640:360:x='max(0,32-t*8)':y=9"
    )
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loop",
            "1",
            "-i",
            str(source_image),
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={330 + shot * 55}:sample_rate=48000:duration={duration}",
            "-t",
            duration,
            "-vf",
            motion,
            "-r",
            "24",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    imported = import_asset(
        project_path,
        source,
        "video_clip",
        candidate_id=candidate_id,
        provider="demo_fixture",
        request_id=job_id,
        notes="Deterministic offline fixture clip generated from the selected frame.",
        shot=shot,
        force=True,
    )
    return {
        "candidate_id": imported.candidate_id,
        "path": imported.destination.relative_to(project_path).as_posix(),
        "shot_number": shot,
        "asset_type": "video_clip",
    }


def render_fixture(project_path: Path, *, job_id: str) -> dict[str, object]:
    candidate_id = "fixture-rough-cut-v001"
    existing = _candidate(project_path, candidate_id)
    if existing is not None and (project_path / str(existing["path"])).exists():
        return _asset_output(existing)

    for shot in FIXTURE_SHOTS:
        if _selected_candidate(project_path, "video_clip", shot) is None:
            raise ValueError(f"Select a video clip for shot {shot} before rendering.")
    write_draft_edit_plan(project_path)
    output = project_path / "assets" / "exports" / "demo_lantern_rough_cut_v001.mp4"
    render_rough_cut(project_path, output)
    imported = import_asset(
        project_path,
        output,
        "export",
        candidate_id=candidate_id,
        provider="demo_fixture",
        request_id=job_id,
        notes="Offline fixture rough cut assembled from two selected clips.",
        label="demo_lantern_rough_cut",
        force=True,
    )
    set_asset_status(project_path, imported.candidate_id, status="selected")
    return {
        "candidate_id": imported.candidate_id,
        "path": imported.destination.relative_to(project_path).as_posix(),
        "asset_type": "export",
    }


def write_fixture_tone(project_path: Path) -> Path:
    """Create a deterministic local WAV useful for renderer/provider tests."""

    target = project_path / "assets" / "audio" / "fixture_tone.wav"
    target.parent.mkdir(parents=True, exist_ok=True)
    sample_rate = 16_000
    frames = bytearray()
    for index in range(sample_rate):
        amplitude = int(1_800 * math.sin(2 * math.pi * 220 * index / sample_rate))
        frames.extend(struct.pack("<h", amplitude))
    temporary = target.with_suffix(".tmp.wav")
    with wave.open(str(temporary), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(bytes(frames))
    atomic_write_bytes(target, temporary.read_bytes())
    temporary.unlink(missing_ok=True)
    return target


def _write_fixture_files(path: Path, slug: str, *, force: bool) -> None:
    targets = {
        "source_brief.md": """# Lantern Crossing

- Source type: original_demo_fixture
- Rights status: original and unrestricted test material
- Target: an eight-second, two-shot fantasy micro-scene
- Constraint: entirely deterministic and offline
""",
        "adaptation.md": """# Adaptation

A courier pauses on a broken bridge as a lantern reveals the safe path. The first shot
establishes uncertainty; the second resolves it with a hopeful step into warm light.
""",
        "script.md": """# Lantern Crossing

EXT. RUINED SKY BRIDGE - DUSK

The courier raises a lantern into blue fog. Golden markers appear across the stones.
The courier steps forward. No dialogue.
""",
    }
    for name, content in targets.items():
        target = path / name
        if force or not target.exists() or "To be generated" in target.read_text(encoding="utf-8"):
            atomic_write_text(target, content.strip() + "\n")

    bible_path = path / "project_bible.json"
    bible = json.loads(bible_path.read_text(encoding="utf-8"))
    bible["project"].update(
        {
            "slug": slug,
            "title": FIXTURE_TITLE,
            "aspect_ratio": "16:9",
            "runtime": FIXTURE_RUNTIME,
            "source_type": "original_demo_fixture",
            "status": "fixture_ready",
        }
    )
    bible["creative_direction"].update(
        {
            "visual_style": "graphic cinematic fantasy, navy fog and amber lantern light",
            "tone": "uncertainty resolving into hope",
            "language": "none",
            "rights_status": "original_demo_fixture",
        }
    )
    atomic_write_text(bible_path, json.dumps(bible, ensure_ascii=False, indent=2) + "\n")

    atomic_write_text(
        path / "characters.json",
        json.dumps(
            {
                "characters": [
                    {
                        "id": "courier",
                        "name": "The Courier",
                        "role": "protagonist",
                        "visual_identity": "small navy cloak, amber lantern, simple silhouette",
                        "wardrobe": "navy traveling cloak",
                        "continuity_notes": "lantern remains in right hand",
                        "reference_prompt": "Simple navy-cloaked courier holding an amber lantern, neutral turnaround",
                        "consistency_prompt": "Keep the navy cloak silhouette and right-hand amber lantern unchanged",
                        "reference_assets": [],
                    }
                ]
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )

    _write_csv(
        path / "shot_table.csv",
        [
            "shot_number", "duration", "camera_movement", "framing", "visual_description",
            "image_prompt", "video_prompt", "dialogue", "narration", "music",
            "sound_effects", "review_status",
        ],
        [
            [1, "4s", "slow push in", "wide", "Courier faces a broken bridge in blue fog", "Navy fog, broken bridge, tiny courier, amber lantern", "Slow push toward lantern as fog drifts", "", "", "low pulse", "wind", "approved"],
            [2, "4s", "gentle track right", "medium wide", "Golden path appears and courier steps forward", "Golden stepping stones revealed through blue fog", "Track with the courier taking one hopeful step", "", "", "warm resolve", "lantern flare", "approved"],
        ],
    )
    _write_csv(
        path / "image_prompts.csv",
        ["shot_number", "candidate_id", "prompt", "reference_assets", "negative_prompt", "status", "selected_asset"],
        [
            [1, "shot-001-a", "Graphic cinematic wide shot, navy fog, broken bridge, amber lantern", "", "text, watermark, photoreal face", "pending", ""],
            [2, "shot-002-a", "Graphic cinematic path of amber stones through navy fog, courier moving", "", "text, watermark, photoreal face", "pending", ""],
        ],
    )
    _write_csv(
        path / "video_prompts.csv",
        ["shot_number", "source_image", "prompt", "duration", "status", "selected_clip"],
        [
            [1, "assets/storyboards/shot_001_img_v001.png", "Slow push in; fog drifts; lantern flickers", "4s", "pending", ""],
            [2, "assets/storyboards/shot_002_img_v001.png", "Gentle track right; courier steps forward", "4s", "pending", ""],
        ],
    )
    _write_csv(
        path / "voice_lines.csv",
        ["line_id", "shot_number", "speaker", "text", "voice_style", "status", "audio_asset"],
        [[1, 2, "Narrator", "The way appears.", "soft and hopeful", "approved", ""]],
    )
    _write_csv(
        path / "sound_plan.csv",
        ["cue_id", "shot_number", "cue_type", "description", "timing", "status", "audio_asset"],
        [
            ["wind-1", 1, "ambience", "soft wind through stone", "full shot", "approved", ""],
            ["flare-2", 2, "sfx", "restrained lantern flare", "at 1.0s", "approved", ""],
        ],
    )


def _fixture_seeded(path: Path) -> bool:
    bible_path = path / "project_bible.json"
    shot_path = path / "shot_table.csv"
    if not bible_path.exists() or not shot_path.exists():
        return False
    try:
        bible = json.loads(bible_path.read_text(encoding="utf-8"))
        with shot_path.open("r", encoding="utf-8", newline="") as file:
            shots = {row.get("shot_number") for row in csv.DictReader(file)}
    except (json.JSONDecodeError, OSError):
        return False
    project = bible.get("project", {}) if isinstance(bible, dict) else {}
    return project.get("status") == "fixture_ready" and shots == {"1", "2"}


def _write_csv(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    buffer = StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    atomic_write_text(path, buffer.getvalue(), newline="")


def _png_bytes(width: int, height: int, shot: int) -> bytes:
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            horizon = y / max(height - 1, 1)
            fog = int(14 + 38 * horizon + 10 * math.sin((x + shot * 57) / 83))
            red, green, blue = 10 + fog // 4, 19 + fog // 2, 38 + fog
            lantern_x = 250 if shot == 1 else 390
            lantern_y = 210 if shot == 1 else 190
            distance = math.hypot(x - lantern_x, y - lantern_y)
            glow = max(0.0, 1.0 - distance / (125 if shot == 1 else 175))
            red = min(255, int(red + 225 * glow))
            green = min(255, int(green + 125 * glow))
            blue = min(255, int(blue + 25 * glow))
            if y > 270 and abs(y - (310 - x * 0.06)) < 14:
                red, green, blue = 42, 49, 65
            rows.extend((red, green, blue))
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return signature + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + _png_chunk(b"IEND", b"")


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def _job_inbox(project_path: Path, job_id: str) -> Path:
    inbox = project_path / "assets" / ".inbox" / job_id
    inbox.mkdir(parents=True, exist_ok=True)
    return inbox


def _candidate(project_path: Path, candidate_id: str) -> dict[str, object] | None:
    return next(
        (item for item in list_asset_candidates(project_path) if item.get("candidate_id") == candidate_id),
        None,
    )


def _selected_candidate(project_path: Path, asset_type: str, shot: int) -> dict[str, object] | None:
    return next(
        (
            item
            for item in list_asset_candidates(project_path)
            if item.get("asset_type") == asset_type
            and str(item.get("shot_number")) == str(shot)
            and item.get("status") == "selected"
        ),
        None,
    )


def _asset_output(candidate: dict[str, object]) -> dict[str, object]:
    return {
        "candidate_id": str(candidate.get("candidate_id", "")),
        "path": str(candidate.get("path", "")),
        "shot_number": candidate.get("shot_number", ""),
        "asset_type": str(candidate.get("asset_type", "")),
        "replayed": True,
    }


def _require_shot(shot: int) -> None:
    if shot not in FIXTURE_SHOTS:
        raise ValueError(f"Fixture shot must be one of {FIXTURE_SHOTS}, got {shot}.")
