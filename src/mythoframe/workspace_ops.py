"""Read-only project footprint facts for local operational screens."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def project_disk_facts(project_path: Path) -> dict[str, Any]:
    """Count project files and bytes without reading media into memory.

    Every directory is enumerated without following symlinks or Windows
    reparse points, and directory identities are visited at most once.  The
    result is advisory operational state, not canonical creative truth.
    """

    root = Path(os.path.abspath(os.fspath(project_path)))
    totals = {
        "canonical": {"files": 0, "bytes": 0},
        "media": {"files": 0, "bytes": 0},
        "handoffs": {"files": 0, "bytes": 0},
    }
    files = 0
    bytes_used = 0
    for relative_parts, size in _regular_project_files(root):
        category = (
            "media"
            if relative_parts and relative_parts[0] == "assets"
            else "handoffs"
            if relative_parts and relative_parts[0] in {"requests", "outputs"}
            else "canonical"
        )
        totals[category]["files"] += 1
        totals[category]["bytes"] += size
        files += 1
        bytes_used += size
    try:
        usage_anchor = Path(root.anchor) if root.anchor else root.parent
        usage = shutil.disk_usage(usage_anchor)
        free_bytes = usage.free
        volume_bytes = usage.total
    except OSError:
        free_bytes = 0
        volume_bytes = 0
    return {
        "files": files,
        "bytes": bytes_used,
        "free_bytes": free_bytes,
        "volume_bytes": volume_bytes,
        "categories": totals,
    }


def _regular_project_files(root: Path) -> Iterator[tuple[tuple[str, ...], int]]:
    """Yield regular-file facts using a non-following, cycle-safe traversal."""

    if not _real_directory_chain(root):
        return
    stack: list[tuple[Path, tuple[str, ...]]] = [(root, ())]
    visited: set[tuple[object, ...]] = set()
    while stack:
        directory, relative_parts = stack.pop()
        try:
            directory_facts = os.lstat(directory)
        except OSError:
            continue
        if (
            _is_link_or_reparse(directory, directory_facts)
            or not stat.S_ISDIR(directory_facts.st_mode)
        ):
            continue
        identity = _directory_identity(directory, directory_facts)
        if identity in visited:
            continue
        visited.add(identity)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    candidate = Path(entry.path)
                    try:
                        facts = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if _is_link_or_reparse(candidate, facts):
                        continue
                    child_parts = (*relative_parts, entry.name)
                    if stat.S_ISDIR(facts.st_mode):
                        stack.append((candidate, child_parts))
                    elif stat.S_ISREG(facts.st_mode):
                        yield child_parts, int(facts.st_size)
        except OSError:
            continue


def _real_directory_chain(path: Path) -> bool:
    """Require the project and all lexical ancestors to be real directories."""

    for current in reversed((path, *path.parents)):
        try:
            facts = os.lstat(current)
        except OSError:
            return False
        if _is_link_or_reparse(current, facts) or not stat.S_ISDIR(facts.st_mode):
            return False
    return True


def _directory_identity(path: Path, facts: os.stat_result) -> tuple[object, ...]:
    device = int(getattr(facts, "st_dev", 0))
    inode = int(getattr(facts, "st_ino", 0))
    if device or inode:
        return ("inode", device, inode)
    return ("path", os.path.normcase(os.path.abspath(os.fspath(path))))


def _is_link_or_reparse(path: Path, facts: os.stat_result) -> bool:
    if stat.S_ISLNK(facts.st_mode):
        return True
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    if int(getattr(facts, "st_file_attributes", 0)) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is None:
        return False
    try:
        return bool(is_junction())
    except OSError:
        return True
