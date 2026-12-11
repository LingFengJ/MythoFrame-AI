"""Generated media import, selection, and missing-file checks."""

from __future__ import annotations

import csv
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Callable

from mythoframe.assets import ASSET_TYPES, asset_path
from mythoframe.project import slugify
from mythoframe.provider_runtime import redact_log_text, redact_value
from mythoframe.schemas import ARTIFACT_STATUSES
from mythoframe.storage import atomic_copy_file, atomic_write_text, project_locked


MANIFEST_FILE = "asset_manifest.json"
MANIFEST_VERSION = 2
SUPPORTED_MANIFEST_VERSIONS = (1, MANIFEST_VERSION)
SOUND_DISPOSITIONS = (
    "unreviewed",
    "native_audio_accepted",
    "intentionally_silent",
    "separate_audio_pending",
)


@dataclass(frozen=True)
class AssetImportResult:
    candidate_id: str
    destination: Path
    manifest_path: Path
    version: int
    provenance: dict[str, object]


@dataclass(frozen=True)
class AssetSelectionResult:
    candidate_id: str
    status: str
    updated_files: tuple[Path, ...]


@dataclass(frozen=True)
class MissingMedia:
    source: str
    field: str
    path: Path


def load_asset_manifest(project_path: Path) -> dict[str, object]:
    path = project_path / MANIFEST_FILE
    if not path.exists():
        return _empty_manifest()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    if data.get("version") not in SUPPORTED_MANIFEST_VERSIONS:
        raise ValueError(f"Unsupported asset manifest version in {path}: {data.get('version')}")
    if not isinstance(data.get("candidates"), list):
        raise ValueError(f"Expected `candidates` list in {path}")
    return {
        **data,
        "version": MANIFEST_VERSION,
        "candidates": [_normalize_candidate(candidate) for candidate in data["candidates"]],
    }


@project_locked
def write_asset_manifest(project_path: Path, data: dict[str, object]) -> Path:
    path = project_path / MANIFEST_FILE
    data = {**data, "version": MANIFEST_VERSION}
    atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
    )
    return path


def list_asset_candidates(project_path: Path, status: str | None = None) -> list[dict[str, object]]:
    candidates = list(load_asset_manifest(project_path).get("candidates", []))
    if status:
        candidates = [
            candidate for candidate in candidates if str(candidate.get("status", "")) == status
        ]
    return candidates


def same_asset_slot(left: dict[str, object], right: dict[str, object]) -> bool:
    """Return whether two candidates compete for the same canonical selection."""

    return _same_selection_slot(left, right)


@project_locked
def import_asset(
    project_path: Path,
    source_path: Path,
    asset_type: str,
    *,
    candidate_id: str | None = None,
    provider: str = "",
    model: str = "",
    settings: dict[str, Any] | None = None,
    job_id: str = "",
    request_id: str = "",
    remote_id: str = "",
    attempt_number: int | None = None,
    input_hash: str = "",
    import_method: str = "manual_file",
    notes: str = "",
    entity: str | None = None,
    shot: int | None = None,
    line: int | None = None,
    cue: str | None = None,
    label: str = "rough_cut",
    version: int | None = 1,
    ext: str | None = None,
    source_label: str = "",
    original_filename: str = "",
    mime_type: str = "",
    generated_utc: str = "",
    sound_disposition: str = "unreviewed",
    force: bool = False,
) -> AssetImportResult:
    if asset_type not in ASSET_TYPES:
        valid = ", ".join(ASSET_TYPES)
        raise ValueError(f"Unknown asset type `{asset_type}`. Valid types: {valid}")
    if not source_path.exists():
        raise FileNotFoundError(f"Asset source does not exist: {source_path}")

    if sound_disposition not in SOUND_DISPOSITIONS:
        raise ValueError(
            f"Invalid sound disposition `{sound_disposition}`. "
            f"Valid values: {', '.join(SOUND_DISPOSITIONS)}"
        )
    if version is not None and version < 1:
        raise ValueError("Asset version must be at least 1.")

    extension = ext or source_path.suffix.removeprefix(".")
    manifest = load_asset_manifest(project_path)
    candidates = list(manifest.get("candidates", []))
    selected_version = version or _next_asset_version(
        candidates,
        asset_type=asset_type,
        entity=entity,
        shot=shot,
        line=line,
        cue=cue,
        label=label,
    )
    destination = asset_path(
        project_path,
        asset_type,
        project_slug=project_path.name,
        entity=entity,
        shot=shot,
        line=line,
        cue=cue,
        label=label,
        version=selected_version,
        ext=extension or None,
    )
    destination = _safe_asset_destination(project_path, destination)
    while version is None and destination.exists():
        selected_version += 1
        destination = asset_path(
            project_path,
            asset_type,
            project_slug=project_path.name,
            entity=entity,
            shot=shot,
            line=line,
            cue=cue,
            label=label,
            version=selected_version,
            ext=extension or None,
        )
        destination = _safe_asset_destination(project_path, destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = _safe_asset_destination(project_path, destination)
    if destination.exists() and not force and source_path.resolve() != destination.resolve():
        raise FileExistsError(f"Asset destination already exists: {destination}")
    if source_path.resolve() != destination.resolve():
        atomic_copy_file(source_path, destination)

    safe_candidate_id = candidate_id or _default_candidate_id(
        asset_type=asset_type,
        entity=entity,
        shot=shot,
        line=line,
        cue=cue,
        version=selected_version,
    )
    if any(candidate.get("candidate_id") == safe_candidate_id for candidate in candidates):
        if not force:
            raise ValueError(f"Asset candidate already exists: {safe_candidate_id}")
        candidates = [
            candidate
            for candidate in candidates
            if candidate.get("candidate_id") != safe_candidate_id
        ]

    imported_utc = _utc_stamp()
    media = inspect_media_file(destination, declared_mime=mime_type)
    provenance: dict[str, object] = {
        "provider_id": provider,
        "model": model,
        "settings": _sanitize_json(settings or {}),
        "job_id": job_id,
        "request_id": request_id,
        "remote_id": remote_id,
        "attempt_number": attempt_number if attempt_number is not None else "",
        "input_hash": input_hash,
        "import_method": import_method,
        "original_filename": original_filename or source_path.name,
        "source_label": source_label or source_path.name,
        "generated_utc": generated_utc,
        "imported_utc": imported_utc,
    }
    candidates.append(
        {
            "candidate_id": safe_candidate_id,
            "asset_type": asset_type,
            "path": _project_relative(project_path, destination),
            "source_path": source_label or source_path.name,
            "provider": provider,
            "request_id": request_id,
            "version": selected_version,
            "provenance": provenance,
            "media": media,
            "status": "generated",
            "notes": notes,
            "sound_disposition": sound_disposition if asset_type == "video_clip" else "",
            "entity": entity or "",
            "shot_number": shot if shot is not None else "",
            "line_id": line if line is not None else "",
            "cue_id": cue or "",
            "label": label,
            "created_utc": imported_utc,
        }
    )
    manifest["candidates"] = candidates
    manifest_path = write_asset_manifest(project_path, manifest)
    return AssetImportResult(
        candidate_id=safe_candidate_id,
        destination=destination,
        manifest_path=manifest_path,
        version=selected_version,
        provenance=provenance,
    )


def _safe_asset_destination(project_path: Path, destination: Path) -> Path:
    """Return a lexical in-project destination and reject symlink/junction escapes."""

    project_lexical = Path(project_path).absolute()
    project_is_junction = getattr(project_lexical, "is_junction", None)
    if project_lexical.is_symlink() or bool(project_is_junction and project_is_junction()):
        raise ValueError("Asset imports reject a project root that is a symbolic link or junction.")
    destination_lexical = Path(destination).absolute()
    try:
        relative = destination_lexical.relative_to(project_lexical)
    except ValueError as exc:
        raise ValueError("Asset destination escapes the project root.") from exc
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError("Asset destination must be a safe project-relative file path.")
    root = project_lexical.resolve()
    safe_destination = root.joinpath(*relative.parts)
    current = root
    for component in relative.parts[:-1]:
        current = current / component
        if current.is_symlink():
            raise ValueError("Asset destination directories cannot be symbolic links.")
    resolved_parent = safe_destination.parent.resolve()
    try:
        resolved_parent.relative_to(root)
    except ValueError as exc:
        raise ValueError("Asset destination directory resolves outside the project root.") from exc
    if safe_destination.is_symlink():
        raise ValueError("Asset destination cannot be a symbolic link.")
    if safe_destination.exists():
        try:
            safe_destination.resolve().relative_to(root)
        except ValueError as exc:
            raise ValueError("Asset destination resolves outside the project root.") from exc
    return safe_destination


@project_locked
def set_asset_status(
    project_path: Path,
    candidate_id: str,
    *,
    status: str = "selected",
    notes: str = "",
    sibling_status: str | None = None,
) -> AssetSelectionResult:
    if status not in ARTIFACT_STATUSES:
        valid = ", ".join(ARTIFACT_STATUSES)
        raise ValueError(f"Invalid asset status `{status}`. Valid statuses: {valid}")
    if sibling_status is not None and sibling_status not in {"generated", "needs_review", "rejected"}:
        raise ValueError(
            "Sibling status must be generated, needs_review, or rejected."
        )

    manifest = load_asset_manifest(project_path)
    candidates = list(manifest.get("candidates", []))
    candidate = None
    for item in candidates:
        if item.get("candidate_id") == candidate_id:
            candidate = item
            break
    if candidate is None:
        raise ValueError(f"Unknown asset candidate: {candidate_id}")

    if status == "selected":
        for item in candidates:
            if (
                item is not candidate
                and (sibling_status is not None or item.get("status") == "selected")
                and _same_selection_slot(item, candidate)
            ):
                item["status"] = sibling_status or "generated"
                item["updated_utc"] = _utc_stamp()
    candidate["status"] = status
    if notes:
        existing = str(candidate.get("notes", "")).strip()
        candidate["notes"] = f"{existing}\n{notes}".strip() if existing else notes
    candidate["updated_utc"] = _utc_stamp()
    manifest["candidates"] = candidates
    manifest_path = write_asset_manifest(project_path, manifest)

    updated_files: list[Path] = [manifest_path]
    if status == "selected":
        updated_files.extend(_apply_selection(project_path, candidate))

    return AssetSelectionResult(
        candidate_id=candidate_id,
        status=status,
        updated_files=tuple(dict.fromkeys(updated_files)),
    )


def missing_media(project_path: Path) -> list[MissingMedia]:
    missing: list[MissingMedia] = []
    seen: set[tuple[str, str, str]] = set()
    for source, field, relative in _referenced_media(project_path):
        if not relative:
            continue
        target = project_path / relative
        key = (source, field, relative)
        if key in seen:
            continue
        seen.add(key)
        if not target.exists():
            missing.append(MissingMedia(source=source, field=field, path=target))
    return missing


def _apply_selection(project_path: Path, candidate: dict[str, object]) -> list[Path]:
    asset_type = str(candidate.get("asset_type", ""))
    relative_path = str(candidate.get("path", ""))
    updated: list[Path] = []

    if asset_type == "storyboard":
        path = project_path / "image_prompts.csv"
        if _update_csv(
            path,
            lambda row: _matches_candidate_or_shot(row, candidate),
            lambda row: _set(row, status="selected", selected_asset=relative_path),
        ):
            updated.append(path)
        video_path = project_path / "video_prompts.csv"
        if _update_csv(
            video_path,
            lambda row: row.get("shot_number") == str(candidate.get("shot_number", "")),
            lambda row: _set(row, source_image=relative_path),
        ):
            updated.append(video_path)
    elif asset_type == "video_clip":
        path = project_path / "video_prompts.csv"
        if _update_csv(
            path,
            lambda row: row.get("shot_number") == str(candidate.get("shot_number", "")),
            lambda row: _set(row, status="selected", selected_clip=relative_path),
        ):
            updated.append(path)
        edit_plan = _update_edit_plan_clip(project_path, candidate, relative_path)
        if edit_plan is not None:
            updated.append(edit_plan)
    elif asset_type == "voice":
        path = project_path / "voice_lines.csv"
        if _update_csv(
            path,
            lambda row: row.get("line_id") == str(candidate.get("line_id", "")),
            lambda row: _set(row, status="selected", audio_asset=relative_path),
        ):
            updated.append(path)
    elif asset_type in ("sfx", "music"):
        path = project_path / "sound_plan.csv"
        if _update_csv(
            path,
            lambda row: row.get("cue_id") == str(candidate.get("cue_id", "")),
            lambda row: _set(row, status="selected", audio_asset=relative_path),
        ):
            updated.append(path)
    elif asset_type == "reference":
        path = _update_character_reference(project_path, candidate, relative_path)
        if path is not None:
            updated.append(path)

    return updated


def _referenced_media(project_path: Path) -> list[tuple[str, str, str]]:
    references: list[tuple[str, str, str]] = []
    for filename, fields in (
        ("image_prompts.csv", ("selected_asset",)),
        ("video_prompts.csv", ("source_image", "selected_clip")),
        ("voice_lines.csv", ("audio_asset",)),
        ("sound_plan.csv", ("audio_asset",)),
    ):
        for row in _read_csv(project_path / filename):
            label = _row_label(row)
            for field in fields:
                value = row.get(field, "")
                if value:
                    references.append((f"{filename}:{label}", field, value))

    edit_plan = project_path / "edit_plan.json"
    if edit_plan.exists():
        try:
            data = json.loads(edit_plan.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, dict):
            for clip in data.get("clips", []):
                if isinstance(clip, dict) and clip.get("video_asset"):
                    references.append(
                        (
                            f"edit_plan.json:shot_{clip.get('shot_number', '')}",
                            "video_asset",
                            str(clip["video_asset"]),
                        )
                    )
            audio = data.get("audio", {})
            if isinstance(audio, dict):
                for group, items in audio.items():
                    if not isinstance(items, list):
                        continue
                    for index, item in enumerate(items, start=1):
                        if isinstance(item, dict) and item.get("asset"):
                            references.append(
                                (f"edit_plan.json:{group}_{index}", "asset", str(item["asset"]))
                            )

    for candidate in list_asset_candidates(project_path):
        path = str(candidate.get("path", ""))
        if path:
            references.append(
                (
                    f"asset_manifest.json:{candidate.get('candidate_id', '')}",
                    "path",
                    path,
                )
            )
    return references


def _update_csv(
    path: Path,
    matcher: Callable[[dict[str, str]], bool],
    updater: Callable[[dict[str, str]], None],
) -> bool:
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        fieldnames = reader.fieldnames or []
        rows = [{key: (value or "").strip() for key, value in row.items()} for row in reader]

    changed = False
    for row in rows:
        if matcher(row):
            updater(row)
            changed = True

    if changed:
        buffer = StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        atomic_write_text(path, buffer.getvalue(), newline="")
    return changed


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            {key: (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(file)
            if any((value or "").strip() for value in row.values())
        ]


def _set(row: dict[str, str], **values: str) -> None:
    for key, value in values.items():
        row[key] = value


def _matches_candidate_or_shot(row: dict[str, str], candidate: dict[str, object]) -> bool:
    if row.get("candidate_id") == str(candidate.get("candidate_id", "")):
        return True
    return row.get("shot_number") == str(candidate.get("shot_number", ""))


def _same_selection_slot(left: dict[str, object], right: dict[str, object]) -> bool:
    if left.get("asset_type") != right.get("asset_type"):
        return False
    fields = {
        "reference": ("entity",),
        "storyboard": ("shot_number",),
        "video_clip": ("shot_number",),
        "voice": ("shot_number", "line_id"),
        "sfx": ("shot_number", "cue_id"),
        "music": ("cue_id",),
        "export": ("label",),
    }.get(str(right.get("asset_type") or ""), ("candidate_id",))
    return all(str(left.get(field) or "") == str(right.get(field) or "") for field in fields)


def _update_edit_plan_clip(
    project_path: Path,
    candidate: dict[str, object],
    relative_path: str,
) -> Path | None:
    path = project_path / "edit_plan.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    clips = data.get("clips")
    if not isinstance(clips, list):
        return None
    changed = False
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        if str(clip.get("shot_number", "")) == str(candidate.get("shot_number", "")):
            clip["video_asset"] = relative_path
            changed = True
    if not changed:
        return None
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


def _update_character_reference(
    project_path: Path,
    candidate: dict[str, object],
    relative_path: str,
) -> Path | None:
    entity = str(candidate.get("entity", ""))
    if not entity:
        return None
    path = project_path / "characters.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    characters = data.get("characters")
    if not isinstance(characters, list):
        return None
    changed = False
    shared_cast = _safe_slug(entity) == "shared-cast-lock"
    for character in characters:
        if not isinstance(character, dict):
            continue
        identifiers = {
            str(character.get("id", "")).strip(),
            _safe_slug(str(character.get("id", ""))),
            _safe_slug(str(character.get("name", ""))),
        }
        if not shared_cast and entity not in identifiers and _safe_slug(entity) not in identifiers:
            continue
        references = character.setdefault("reference_assets", [])
        if isinstance(references, list) and relative_path not in references:
            references.append(relative_path)
            changed = True
    if not changed:
        return None
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


def _project_relative(project_path: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(project_path.resolve()).as_posix()
    except ValueError as exc:
        raise ValueError(f"Asset path must stay inside project: {path}") from exc


def _default_candidate_id(
    *,
    asset_type: str,
    entity: str | None,
    shot: int | None,
    line: int | None,
    cue: str | None,
    version: int,
) -> str:
    parts = [asset_type]
    if entity:
        parts.append(slugify(entity))
    if shot is not None:
        parts.append(f"shot-{shot:03d}")
    if line is not None:
        parts.append(f"line-{line:03d}")
    if cue:
        parts.append(slugify(cue))
    parts.append(f"v{version:03d}")
    return "_".join(parts)


def inspect_media_file(path: Path, *, declared_mime: str = "") -> dict[str, object]:
    """Capture portable integrity and best-effort playback facts without changing media."""

    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    mime_type = declared_mime.split(";", 1)[0].strip().lower()
    if not mime_type:
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    facts: dict[str, object] = {
        "sha256": digest.hexdigest(),
        "bytes": path.stat().st_size,
        "mime_type": mime_type,
        "width": None,
        "height": None,
        "duration_seconds": None,
        "frame_rate": None,
        "video_codec": "",
        "audio_codec": "",
        "audio_sample_rate": None,
        "audio_channels": None,
        "audio_channel_layout": "",
        "has_audio": None,
    }

    if path.suffix.lower() == ".png":
        with path.open("rb") as source:
            header = source.read(24)
        if len(header) >= 24 and header.startswith(b"\x89PNG\r\n\x1a\n"):
            facts["width"] = int.from_bytes(header[16:20], "big")
            facts["height"] = int.from_bytes(header[20:24], "big")
    elif path.suffix.lower() in {".wav", ".wave"}:
        try:
            with wave.open(str(path), "rb") as audio:
                rate = audio.getframerate()
                facts["duration_seconds"] = round(audio.getnframes() / rate, 6) if rate else None
                facts["audio_codec"] = "pcm"
                facts["has_audio"] = True
        except (wave.Error, EOFError):
            pass

    probe = _find_ffprobe(path)
    if probe:
        try:
            completed = subprocess.run(
                [
                    probe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,sample_rate,channels,channel_layout",
                    "-of",
                    "json",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            payload = json.loads(completed.stdout)
            format_info = payload.get("format", {})
            if isinstance(format_info, dict) and format_info.get("duration") not in (None, ""):
                facts["duration_seconds"] = round(float(format_info["duration"]), 6)
            streams = payload.get("streams", [])
            if isinstance(streams, list):
                audio_streams = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"]
                video_streams = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"]
                facts["has_audio"] = bool(audio_streams)
                if audio_streams:
                    audio = audio_streams[0]
                    facts["audio_codec"] = str(audio.get("codec_name") or "")
                    try:
                        facts["audio_sample_rate"] = int(audio.get("sample_rate") or 0) or None
                    except (TypeError, ValueError):
                        facts["audio_sample_rate"] = None
                    try:
                        facts["audio_channels"] = int(audio.get("channels") or 0) or None
                    except (TypeError, ValueError):
                        facts["audio_channels"] = None
                    facts["audio_channel_layout"] = str(audio.get("channel_layout") or "")
                if video_streams:
                    video = video_streams[0]
                    facts["video_codec"] = str(video.get("codec_name") or "")
                    facts["width"] = video.get("width") or facts["width"]
                    facts["height"] = video.get("height") or facts["height"]
                    for field in ("avg_frame_rate", "r_frame_rate"):
                        raw_rate = str(video.get(field) or "").strip()
                        if not raw_rate or raw_rate in {"0", "0/0"}:
                            continue
                        numerator, separator, denominator = raw_rate.partition("/")
                        try:
                            rate = (
                                float(numerator) / float(denominator)
                                if separator
                                else float(numerator)
                            )
                        except (TypeError, ValueError, ZeroDivisionError):
                            continue
                        if rate > 0:
                            facts["frame_rate"] = round(rate, 6)
                            break
        except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
            pass
    return facts


def _find_ffprobe(path: Path) -> str | None:
    """Find ffprobe beside the configured/bundled FFmpeg as well as on PATH."""

    system = shutil.which("ffprobe")
    if system:
        return system
    configured = os.environ.get("MYTHOFRAME_FFPROBE", "").strip()
    if configured and Path(configured).is_file():
        return configured
    configured_ffmpeg = os.environ.get("MYTHOFRAME_FFMPEG", "").strip()
    if configured_ffmpeg:
        executable = "ffprobe.exe" if Path(configured_ffmpeg).suffix.lower() == ".exe" else "ffprobe"
        sibling = Path(configured_ffmpeg).with_name(executable)
        if sibling.is_file():
            return str(sibling)
    resolved = path.resolve()
    workspace = next(
        (
            ancestor
            for ancestor in (resolved.parent, *resolved.parents)
            if (ancestor / ".tools").is_dir()
        ),
        None,
    )
    if workspace is None:
        workspace = next(
            (ancestor.parent for ancestor in resolved.parents if ancestor.name == "projects"),
            None,
        )
    if workspace is not None:
        candidates = sorted(
            [
                *workspace.glob(".tools/ffmpeg-*/bin/ffprobe.exe"),
                *workspace.glob(".tools/ffmpeg-*/bin/ffprobe"),
            ]
        )
        if candidates:
            return str(candidates[-1])
    return None


def _next_asset_version(
    candidates: list[dict[str, object]],
    *,
    asset_type: str,
    entity: str | None,
    shot: int | None,
    line: int | None,
    cue: str | None,
    label: str,
) -> int:
    versions = [
        int(candidate.get("version") or _version_from_path(str(candidate.get("path") or "")) or 0)
        for candidate in candidates
        if candidate.get("asset_type") == asset_type
        and str(candidate.get("entity") or "") == str(entity or "")
        and str(candidate.get("shot_number") or "") == str(shot if shot is not None else "")
        and str(candidate.get("line_id") or "") == str(line if line is not None else "")
        and str(candidate.get("cue_id") or "") == str(cue or "")
        and (asset_type != "export" or str(candidate.get("label") or "rough_cut") == label)
    ]
    return max(versions, default=0) + 1


def _version_from_path(path: str) -> int | None:
    match = re.search(r"_v(\d{3,})(?:\.[^.]+)?$", path)
    return int(match.group(1)) if match else None


def _normalize_candidate(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Asset manifest candidates must be JSON objects.")
    candidate = dict(value)
    source_path = str(candidate.get("source_path") or "")
    created_utc = str(candidate.get("created_utc") or "")
    provenance = candidate.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    candidate["provenance"] = {
        "provider_id": str(provenance.get("provider_id") or candidate.get("provider") or ""),
        "model": str(provenance.get("model") or ""),
        "settings": _sanitize_json(provenance.get("settings") if isinstance(provenance.get("settings"), dict) else {}),
        "job_id": str(provenance.get("job_id") or ""),
        "source_job_id": str(provenance.get("source_job_id") or ""),
        "request_id": str(provenance.get("request_id") or candidate.get("request_id") or ""),
        "remote_id": str(provenance.get("remote_id") or ""),
        "attempt_number": provenance.get("attempt_number", ""),
        "input_hash": str(provenance.get("input_hash") or ""),
        "import_method": str(provenance.get("import_method") or "legacy"),
        "original_filename": str(provenance.get("original_filename") or Path(source_path).name),
        "source_label": str(provenance.get("source_label") or Path(source_path).name),
        "generated_utc": str(provenance.get("generated_utc") or ""),
        "imported_utc": str(provenance.get("imported_utc") or created_utc),
    }
    if not isinstance(candidate.get("media"), dict):
        candidate["media"] = {}
    candidate["version"] = int(candidate.get("version") or _version_from_path(str(candidate.get("path") or "")) or 1)
    if candidate.get("asset_type") == "video_clip":
        disposition = str(candidate.get("sound_disposition") or "unreviewed")
        candidate["sound_disposition"] = disposition if disposition in SOUND_DISPOSITIONS else "unreviewed"
    else:
        candidate["sound_disposition"] = ""
    return candidate


def _sanitize_json(value: Any) -> Any:
    value = redact_value(value)
    if isinstance(value, dict):
        return {str(key): _sanitize_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(item) for item in value]
    if isinstance(value, str):
        return redact_log_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_log_text(str(value))


def _empty_manifest() -> dict[str, object]:
    return {"version": MANIFEST_VERSION, "candidates": []}


def _row_label(row: dict[str, str]) -> str:
    for key in ("candidate_id", "line_id", "cue_id", "shot_number"):
        if row.get(key):
            return f"{key}_{row[key]}"
    return "row"


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_slug(value: str) -> str:
    try:
        return slugify(value)
    except ValueError:
        return ""
