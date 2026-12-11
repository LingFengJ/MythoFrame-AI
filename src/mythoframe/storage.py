"""Atomic file operations, project locks, and optimistic revisions."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import BinaryIO, Callable, Concatenate, Iterator, ParamSpec, TypeVar

from mythoframe.schemas import PROJECT_FILES


REVISION_FILES = (
    *PROJECT_FILES,
    "asset_manifest.json",
    "production_profile.json",
    "continuity_review.json",
    "creative_attempts.json",
    "worlds.json",
    "manual_generation_plan.json",
    "episode_brief.json",
    "continuity_plan.json",
    "production/frames.json",
)
REVISION_DIRS = ("requests/pending", "requests/completed")


class ProjectLockTimeout(TimeoutError):
    """Raised when another thread or process holds a project write lock."""


class RevisionConflict(RuntimeError):
    """Raised when a mutation was based on an out-of-date project snapshot."""

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(
            "Project changed after it was loaded. Refresh and retry the operation "
            f"(expected revision {expected}, current revision {actual})."
        )
        self.expected = expected
        self.actual = actual


_locks_guard = threading.Lock()
_thread_locks: dict[str, threading.RLock] = {}
_thread_state = threading.local()
P = ParamSpec("P")
R = TypeVar("R")
_WINDOWS_REPLACE_RETRY = os.name == "nt"


def _atomic_replace(source: Path, destination: Path) -> None:
    """Tolerate short Windows handle conflicts without losing atomicity.

    Never remove the destination first or change permissions. Persistent access
    denial still fails, preserving the previous file; retries total <1 second.
    """
    delays = (0.02, 0.05, 0.1, 0.2, 0.4)
    for attempt in range(len(delays) + 1):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if (not _WINDOWS_REPLACE_RETRY or getattr(exc, "winerror", None) not in {5, 32, 33}
                    or attempt == len(delays)):
                raise
            time.sleep(delays[attempt])


def atomic_write_text(
    path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = "\n",
) -> Path:
    """Write text beside the target, fsync it, and atomically replace the target."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary = Path(raw_path)
        with os.fdopen(descriptor, "w", encoding=encoding, newline=newline) as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        _preserve_mode(path, temporary)
        _atomic_replace(temporary, path)
        _fsync_directory(path.parent)
        return path
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def atomic_write_bytes(path: Path, content: bytes) -> Path:
    """Write bytes beside the target, fsync them, and atomically replace it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary = Path(raw_path)
        with os.fdopen(descriptor, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        _preserve_mode(path, temporary)
        _atomic_replace(temporary, path)
        _fsync_directory(path.parent)
        return path
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def atomic_copy_file(source: Path, destination: Path) -> Path:
    """Copy a file to a temporary sibling and atomically promote it."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
        os.close(descriptor)
        temporary = Path(raw_path)
        shutil.copy2(source, temporary)
        sync_descriptor = os.open(temporary, os.O_RDWR)
        try:
            os.fsync(sync_descriptor)
        finally:
            os.close(sync_descriptor)
        _atomic_replace(temporary, destination)
        _fsync_directory(destination.parent)
        return destination
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def atomic_copy_stream(source: BinaryIO, destination: Path) -> Path:
    """Copy an open binary stream to a temporary sibling and promote it."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
        temporary = Path(raw_path)
        with os.fdopen(descriptor, "wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        _atomic_replace(temporary, destination)
        _fsync_directory(destination.parent)
        return destination
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


@contextmanager
def project_lock(project_path: Path, timeout: float = 10.0) -> Iterator[None]:
    """Acquire a re-entrant thread lock and an inter-process project file lock."""

    project_path = project_path.resolve()
    project_path.mkdir(parents=True, exist_ok=True)
    key = str(project_path).casefold() if os.name == "nt" else str(project_path)
    local_lock = _local_lock(key)
    if not local_lock.acquire(timeout=max(timeout, 0.0)):
        raise ProjectLockTimeout(f"Timed out waiting for project lock: {project_path}")

    held = getattr(_thread_state, "held", None)
    if held is None:
        held = {}
        _thread_state.held = held

    try:
        if key in held:
            held[key]["depth"] += 1
            try:
                yield
            finally:
                held[key]["depth"] -= 1
            return

        lock_path = project_path / ".mythoframe.lock"
        handle = lock_path.open("a+b")
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        try:
            _acquire_file_lock(handle, lock_path, timeout)
        except Exception:
            handle.close()
            raise
        held[key] = {"handle": handle, "depth": 1}
        try:
            yield
        finally:
            held.pop(key, None)
            _release_file_lock(handle)
            handle.close()
    finally:
        local_lock.release()


def project_revision(project_path: Path) -> str:
    """Hash canonical state and durable requests represented by a snapshot."""

    digest = hashlib.sha256()
    paths: list[Path] = []
    for relative in REVISION_FILES:
        candidate = project_path / relative
        if candidate.is_file():
            paths.append(candidate)
    for relative in REVISION_DIRS:
        directory = project_path / relative
        if directory.exists():
            paths.extend(path for path in directory.rglob("*") if path.is_file())

    for path in sorted(paths, key=lambda value: value.relative_to(project_path).as_posix()):
        relative = path.relative_to(project_path).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        with path.open("rb") as file:
            while chunk := file.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def assert_project_revision(project_path: Path, expected: str | None) -> str:
    """Return the current revision or raise when an expected revision is stale."""

    actual = project_revision(project_path)
    if expected and expected != actual:
        raise RevisionConflict(expected, actual)
    return actual


def project_locked(
    function: Callable[Concatenate[Path, P], R],
) -> Callable[Concatenate[Path, P], R]:
    """Decorate a mutation whose first argument is a project path."""

    @wraps(function)
    def wrapper(project_path: Path, *args: P.args, **kwargs: P.kwargs) -> R:
        with project_lock(project_path):
            return function(project_path, *args, **kwargs)

    return wrapper


def _local_lock(key: str) -> threading.RLock:
    with _locks_guard:
        return _thread_locks.setdefault(key, threading.RLock())


def _acquire_file_lock(handle: BinaryIO, path: Path, timeout: float) -> None:
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise ProjectLockTimeout(f"Timed out waiting for project lock: {path}") from exc
            time.sleep(0.025)


def _release_file_lock(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _preserve_mode(existing: Path, temporary: Path) -> None:
    if existing.exists():
        os.chmod(temporary, existing.stat().st_mode)


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
