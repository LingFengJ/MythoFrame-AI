"""Lightweight project-list summaries.

This path intentionally avoids the full dashboard snapshot.  It reads only
small canonical planning metadata, bounded request names, the manifest JSON,
and the canonical revision stream.  In particular, it never opens media files
or recursively inventories the project tree.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mythoframe.media import MANIFEST_FILE, SUPPORTED_MANIFEST_VERSIONS
from mythoframe.schemas import PROJECT_FILES
from mythoframe.storage import project_lock, project_revision
from mythoframe.workflow import stage_statuses


def lightweight_project_summary(project_path: Path) -> dict[str, Any]:
    """Return the stable project-list shape without building a full snapshot."""

    with project_lock(project_path):
        bible = _json_object(project_path / "project_bible.json")
        project = bible.get("project", {}) if isinstance(bible, dict) else {}
        statuses = stage_statuses(project_path)
        asset_count, tracked_media_bytes = _asset_candidate_facts(project_path)
        return {
            "slug": project_path.name,
            "title": str(project.get("title") or project_path.name),
            "status": str(project.get("status") or "planning"),
            "aspect_ratio": str(project.get("aspect_ratio") or "16:9"),
            "runtime": str(project.get("runtime") or "60-90 seconds"),
            "revision": project_revision(project_path),
            "ready_stages": sum(status.status == "ready" for status in statuses),
            "total_stages": len(statuses),
            "pending_requests": _pending_request_count(project_path),
            "asset_count": asset_count,
            "tracked_media_bytes": tracked_media_bytes,
            "last_activity_utc": _last_activity_utc(project_path),
        }


def _json_object(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as file:
        value = json.load(file)
    return value if isinstance(value, dict) else {}


def _pending_request_count(project_path: Path) -> int:
    pending = project_path / "requests" / "pending"
    if not pending.is_dir():
        return 0
    # The listing only needs the count.  Parsing every request's prompt and
    # metadata would make list latency depend on prompt size for no benefit.
    return sum(1 for path in pending.glob("*.request.md") if path.is_file())


def _asset_candidate_facts(project_path: Path) -> tuple[int, int]:
    manifest_path = project_path / MANIFEST_FILE
    if not manifest_path.exists():
        return 0, 0
    manifest = _json_object(manifest_path)
    if manifest.get("version") not in SUPPORTED_MANIFEST_VERSIONS:
        raise ValueError(
            f"Unsupported asset manifest version in {manifest_path}: "
            f"{manifest.get('version')}"
        )
    candidates = manifest.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError(f"Expected `candidates` list in {manifest_path}")
    media_by_path: dict[str, int] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        relative = str(candidate.get("path") or "")
        media = candidate.get("media")
        if not relative or not isinstance(media, dict):
            continue
        try:
            size = max(0, int(media.get("bytes") or 0))
        except (TypeError, ValueError):
            size = 0
        media_by_path[relative] = max(media_by_path.get(relative, 0), size)
    return len(candidates), sum(media_by_path.values())


def _last_activity_utc(project_path: Path) -> str:
    names = (
        *PROJECT_FILES,
        MANIFEST_FILE,
        "worlds.json",
        "continuity_review.json",
        "production_profile.json",
        "creative_attempts.json",
    )
    timestamps = [
        target.stat().st_mtime
        for name in names
        if (target := project_path / name).is_file()
    ]
    for relative in ("requests/pending", "requests/completed", "assets/exports"):
        target = project_path / relative
        if target.is_dir():
            timestamps.append(target.stat().st_mtime)
    if not timestamps:
        timestamps.append(project_path.stat().st_mtime)
    return (
        datetime.fromtimestamp(max(timestamps), timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
