"""Controlled browser upload staging, type checks, and cleanup policy."""

from __future__ import annotations

import errno
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from mythoframe.local_runtime import confined_workspace_path, path_is_link_or_junction
from mythoframe.storage import atomic_copy_file


@dataclass(frozen=True)
class UploadPolicy:
    extensions: tuple[str, ...]
    content_types: tuple[str, ...]
    max_bytes: int


@dataclass(frozen=True)
class StagedUpload:
    path: Path
    original_name: str
    content_type: str
    size: int


class StorageFullError(OSError):
    """Raised with a stable message when local staging runs out of space."""


UPLOAD_POLICIES = {
    "reference": UploadPolicy((".png", ".jpg", ".jpeg", ".webp"), ("image/png", "image/jpeg", "image/webp"), 25 * 1024 * 1024),
    "storyboard": UploadPolicy((".png", ".jpg", ".jpeg", ".webp"), ("image/png", "image/jpeg", "image/webp"), 25 * 1024 * 1024),
    "video_clip": UploadPolicy((".mp4", ".webm", ".mov"), ("video/mp4", "video/webm", "video/quicktime"), 500 * 1024 * 1024),
    "voice": UploadPolicy((".wav", ".mp3", ".m4a", ".ogg"), ("audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4", "audio/ogg"), 100 * 1024 * 1024),
    "sfx": UploadPolicy((".wav", ".mp3", ".m4a", ".ogg"), ("audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4", "audio/ogg"), 100 * 1024 * 1024),
    "music": UploadPolicy((".wav", ".mp3", ".m4a", ".ogg"), ("audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4", "audio/ogg"), 200 * 1024 * 1024),
    "export": UploadPolicy((".mp4", ".mov", ".webm"), ("video/mp4", "video/quicktime", "video/webm"), 1000 * 1024 * 1024),
}


def stage_upload(
    workspace_root: Path,
    *,
    asset_type: str,
    filename: str,
    content_type: str,
    declared_length: int,
    stream: BinaryIO,
) -> StagedUpload:
    try:
        policy = UPLOAD_POLICIES[asset_type]
    except KeyError as exc:
        raise ValueError(f"Browser upload is not supported for asset type: {asset_type}") from exc
    safe_name = _safe_filename(filename)
    suffix = Path(safe_name).suffix.lower()
    normalized_type = content_type.split(";", 1)[0].strip().lower()
    if suffix not in policy.extensions:
        raise ValueError(f"Unsupported {asset_type} file extension: {suffix or '(none)'}")
    if normalized_type not in policy.content_types:
        raise ValueError(f"Unsupported {asset_type} content type: {normalized_type or '(none)'}")
    if declared_length < 1 or declared_length > policy.max_bytes:
        raise ValueError(
            f"{asset_type} upload must be between 1 byte and {policy.max_bytes // (1024 * 1024)} MB."
        )

    staging = confined_workspace_path(workspace_root, ".mythoframe", "staging", "uploads")
    staging.mkdir(parents=True, exist_ok=True)
    # Recheck after mkdir so a pre-existing junction/reparse component cannot
    # turn upload staging into an out-of-workspace write target.
    staging = confined_workspace_path(workspace_root, ".mythoframe", "staging", "uploads")
    target = staging / f"{secrets.token_hex(16)}{suffix}"
    remaining = declared_length
    header = bytearray()
    try:
        with target.open("xb") as destination:
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("Upload ended before Content-Length bytes were received.")
                if len(header) < 32:
                    header.extend(chunk[: 32 - len(header)])
                destination.write(chunk)
                remaining -= len(chunk)
            destination.flush()
            os.fsync(destination.fileno())
        _validate_signature(bytes(header), suffix, normalized_type)
        return StagedUpload(target, safe_name, normalized_type, declared_length)
    except OSError as exc:
        target.unlink(missing_ok=True)
        if exc.errno == errno.ENOSPC:
            raise StorageFullError(
                errno.ENOSPC,
                "Local staging disk is full; no canonical asset was changed.",
            ) from exc
        raise
    except Exception:
        target.unlink(missing_ok=True)
        raise


def stage_provider_artifact(
    project_path: Path,
    *,
    inbox_key: str,
    candidate_id: str,
    asset_type: str,
    filename: str,
    content_type: str,
    source_path: Path,
) -> StagedUpload:
    """Atomically copy and validate a provider file inside a project inbox."""

    try:
        policy = UPLOAD_POLICIES[asset_type]
    except KeyError as exc:
        raise ValueError(
            f"Provider collection is not supported for asset type: {asset_type}"
        ) from exc
    safe_name = _safe_filename(filename)
    safe_inbox_key = validate_candidate_id(inbox_key)
    safe_candidate_id = validate_candidate_id(candidate_id)
    suffix = Path(safe_name).suffix.lower()
    normalized_type = content_type.split(";", 1)[0].strip().lower()
    if suffix not in policy.extensions:
        raise ValueError(
            f"Unsupported {asset_type} file extension: {suffix or '(none)'}"
        )
    if normalized_type not in policy.content_types:
        raise ValueError(
            f"Unsupported {asset_type} content type: {normalized_type or '(none)'}"
        )
    if source_path.is_symlink():
        raise ValueError("Collected artifact sources cannot be symbolic links.")
    if not source_path.is_file():
        raise FileNotFoundError(f"Collected artifact source does not exist: {source_path}")
    declared_length = source_path.stat().st_size
    if declared_length < 1 or declared_length > policy.max_bytes:
        raise ValueError(
            f"{asset_type} artifact must be between 1 byte and "
            f"{policy.max_bytes // (1024 * 1024)} MB."
        )

    inbox = (
        project_path.resolve()
        / "assets"
        / ".inbox"
        / "provider"
        / safe_inbox_key
    )
    target = inbox / f"{safe_candidate_id}{suffix}"
    try:
        atomic_copy_file(source_path, target)
        copied_length = target.stat().st_size
        if copied_length != declared_length:
            raise ValueError(
                "Collected artifact changed while it was copied; canonical state was not changed."
            )
        with target.open("rb") as source:
            _validate_signature(source.read(32), suffix, normalized_type)
        return StagedUpload(target, safe_name, normalized_type, copied_length)
    except OSError as exc:
        target.unlink(missing_ok=True)
        if exc.errno == errno.ENOSPC:
            raise StorageFullError(
                errno.ENOSPC,
                "Local project inbox disk is full; no canonical asset was changed.",
            ) from exc
        raise
    except Exception:
        target.unlink(missing_ok=True)
        raise


def cleanup_staging(workspace_root: Path, *, max_age_seconds: float = 24 * 3600) -> list[Path]:
    root = confined_workspace_path(workspace_root, ".mythoframe", "staging")
    if not root.exists():
        return []
    if path_is_link_or_junction(root) or not root.is_dir():
        raise ValueError("Upload staging must be a regular workspace-local directory.")
    cutoff = time.time() - max(0.0, max_age_seconds)
    removed: list[Path] = []
    paths: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if path_is_link_or_junction(path):
                    raise ValueError(
                        f"Upload staging cannot contain a symlink, junction, or reparse point: {path}"
                    )
                paths.append(path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif not entry.is_file(follow_symlinks=False):
                    raise ValueError(f"Upload staging contains an unsupported filesystem entry: {path}")
    for path in sorted(paths, key=lambda item: len(item.parts), reverse=True):
        if path.is_file() and path.name != ".mythoframe.lock" and path.stat().st_mtime <= cutoff:
            path.unlink(missing_ok=True)
            removed.append(path)
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return removed


def validate_candidate_id(value: str) -> str:
    candidate = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", candidate):
        raise ValueError("candidate_id must use 1-120 letters, numbers, dots, hyphens, or underscores.")
    return candidate


def _safe_filename(value: str) -> str:
    name = value.strip()
    if not name or name != Path(name).name or "/" in name or "\\" in name or len(name) > 180:
        raise ValueError("Upload filename must be a simple local filename up to 180 characters.")
    return name


def _validate_signature(header: bytes, suffix: str, content_type: str) -> None:
    valid = False
    if suffix == ".png":
        valid = header.startswith(b"\x89PNG\r\n\x1a\n")
    elif suffix in {".jpg", ".jpeg"}:
        valid = header.startswith(b"\xff\xd8\xff")
    elif suffix == ".webp":
        valid = header.startswith(b"RIFF") and header[8:12] == b"WEBP"
    elif suffix in {".mp4", ".mov", ".m4a"}:
        valid = len(header) >= 12 and header[4:8] == b"ftyp"
    elif suffix == ".webm":
        valid = header.startswith(b"\x1a\x45\xdf\xa3")
    elif suffix == ".wav":
        valid = header.startswith(b"RIFF") and header[8:12] == b"WAVE"
    elif suffix == ".mp3":
        valid = header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0)
    elif suffix == ".ogg":
        valid = header.startswith(b"OggS")
    if not valid:
        raise ValueError(
            f"File signature does not match {suffix} / {content_type}; upload was discarded."
        )
