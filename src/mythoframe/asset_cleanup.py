"""Fail-closed, reversible cleanup for rejected project assets.

Cleanup is deliberately two phase.  Planning is read-only and explains why
every manifest candidate is eligible or protected.  Execution re-plans under
the project lock, stages files with same-volume renames, atomically removes the
matching manifest records, restores both the original manifest and staged files
if that write fails, and only then purges the private staging transaction.
"""

from __future__ import annotations

import csv
import json
import os
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence
from uuid import uuid4

from mythoframe.media import load_asset_manifest, write_asset_manifest
from mythoframe.schemas import ARTIFACT_STATUSES
from mythoframe.storage import (
    atomic_write_bytes,
    assert_project_revision,
    project_lock,
    project_revision,
)


_CANONICAL_JSON_FILES = (
    "project_bible.json",
    "characters.json",
    "edit_plan.json",
    "continuity_review.json",
    "creative_attempts.json",
    "worlds.json",
    "production_profile.json",
)

_CANONICAL_CSV_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "image_prompts.csv": (("candidate_id",), ("reference_assets", "selected_asset")),
    "video_prompts.csv": ((), ("source_image", "selected_clip")),
    "voice_lines.csv": ((), ("audio_asset",)),
    "sound_plan.csv": ((), ("audio_asset",)),
}


class AssetCleanupBlocked(ValueError):
    """Raised when any explicitly requested candidate cannot be removed."""

    def __init__(self, failures: list[dict[str, Any]]) -> None:
        self.failures = failures
        summary = "; ".join(
            f"{item['candidate_id']}: "
            + ", ".join(str(reason["code"]) for reason in item["reasons"])
            for item in failures
        )
        super().__init__(f"Asset cleanup is blocked: {summary}")


@dataclass(frozen=True)
class _ManifestSnapshot:
    content: bytes
    mode: int
    atime_ns: int
    mtime_ns: int


def plan_rejected_asset_cleanup(project_path: Path) -> dict[str, Any]:
    """Return a read-only rejected-asset eligibility plan."""

    _assert_real_project_directory(project_path)
    with project_lock(project_path):
        _assert_real_project_directory(project_path)
        return _build_cleanup_plan(project_path)


def execute_rejected_asset_cleanup(
    project_path: Path,
    candidate_ids: Sequence[str],
    *,
    expected_revision: str,
    confirmed: bool,
) -> dict[str, Any]:
    """Remove explicitly confirmed eligible rejected candidates.

    ``confirmed=False`` performs the complete revision and eligibility check
    but returns without staging, editing the manifest, or deleting anything.
    Unknown, duplicate, or protected requested IDs fail the whole call before
    any file is moved.
    """

    requested = _requested_candidate_ids(candidate_ids)
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise ValueError("expected_revision is required for asset cleanup.")
    if not isinstance(confirmed, bool):
        raise ValueError("confirmed must be a boolean.")

    _assert_real_project_directory(project_path)
    with project_lock(project_path):
        _assert_real_project_directory(project_path)
        revision_before = assert_project_revision(project_path, expected_revision)
        plan = _build_cleanup_plan(project_path)
        records_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in [*plan["eligible"], *plan["protected"]]:
            records_by_id[str(record["candidate_id"])].append(record)

        failures: list[dict[str, Any]] = []
        selected_records: list[dict[str, Any]] = []
        for candidate_id in requested:
            matches = records_by_id.get(candidate_id, [])
            if not matches:
                failures.append(
                    {
                        "candidate_id": candidate_id,
                        "reasons": [_reason("unknown_candidate", "Candidate is not in the manifest.")],
                    }
                )
                continue
            if len(matches) != 1:
                failures.append(
                    {
                        "candidate_id": candidate_id,
                        "reasons": [
                            _reason(
                                "duplicate_manifest_candidate_id",
                                "Candidate ID is not unique in the manifest.",
                            )
                        ],
                    }
                )
                continue
            record = matches[0]
            if not record["eligible"]:
                failures.append(
                    {
                        "candidate_id": candidate_id,
                        "reasons": record["reasons"],
                    }
                )
                continue
            selected_records.append(record)
        if failures:
            raise AssetCleanupBlocked(failures)

        planned_bytes = sum(int(record["bytes"]) for record in selected_records)
        if not confirmed:
            return {
                "executed": False,
                "confirmed": False,
                "confirmation_required": True,
                "revision": revision_before,
                "candidate_ids": requested,
                "planned_count": len(selected_records),
                "planned_bytes": planned_bytes,
                "removed_count": 0,
                "removed_bytes": 0,
                "removed": [],
                "reasons": [
                    _reason(
                        "confirmation_required",
                        "Eligible rejected assets were not removed because confirmation is false.",
                    )
                ],
            }

        manifest_snapshot = _capture_manifest_snapshot(project_path)
        manifest = load_asset_manifest(project_path)
        staging = _create_staging_transaction(project_path)
        moved: list[tuple[Path, Path]] = []
        manifest_write_started = False
        try:
            for record in selected_records:
                source, size, error = _inspect_asset_path(project_path, record["path"])
                if error is not None or source is None or size != record["bytes"]:
                    code = str(error or "asset_changed_during_cleanup")
                    raise RuntimeError(
                        f"Asset changed after cleanup planning ({record['candidate_id']}: {code})."
                    )
                relative_inside_assets = PurePosixPath(record["path"]).relative_to("assets")
                staged = staging.joinpath(*relative_inside_assets.parts)
                staged.parent.mkdir(parents=True, exist_ok=True)
                _assert_safe_directory_chain(staging.parent.parent, staged.parent)
                os.replace(source, staged)
                moved.append((source, staged))

            requested_set = set(requested)
            manifest["candidates"] = [
                candidate
                for candidate in manifest.get("candidates", [])
                if str(candidate.get("candidate_id") or "") not in requested_set
            ]
            manifest_write_started = True
            write_asset_manifest(project_path, manifest)
        except Exception as exc:
            restore_errors: list[str] = []
            if manifest_write_started:
                try:
                    _restore_manifest_snapshot(project_path, manifest_snapshot)
                except Exception as restore_exc:
                    restore_errors.append(
                        f"{project_path / 'asset_manifest.json'}: {restore_exc}"
                    )
            restore_errors.extend(_restore_staged_files(moved, staging))
            if restore_errors:
                raise RuntimeError(
                    "Asset cleanup failed and one or more transaction files could not be restored: "
                    + "; ".join(restore_errors)
                ) from exc
            raise

        _purge_staged_files(moved, staging)
        removed = [
            {
                "candidate_id": record["candidate_id"],
                "path": record["path"],
                "bytes": record["bytes"],
                "reason": "eligible_rejected_asset",
            }
            for record in selected_records
        ]
        return {
            "executed": True,
            "confirmed": True,
            "confirmation_required": False,
            "revision_before": revision_before,
            "revision": project_revision(project_path),
            "candidate_ids": requested,
            "planned_count": len(selected_records),
            "planned_bytes": planned_bytes,
            "removed_count": len(removed),
            "removed_bytes": planned_bytes,
            "removed": removed,
            "reasons": [
                _reason(
                    "cleanup_completed",
                    f"Removed {len(removed)} rejected asset candidate(s).",
                )
            ],
        }


def _build_cleanup_plan(project_path: Path) -> dict[str, Any]:
    manifest = load_asset_manifest(project_path)
    raw_candidates = list(manifest.get("candidates", []))
    candidate_ids = [str(item.get("candidate_id") or "") for item in raw_candidates]
    id_counts = Counter(candidate_ids)
    normalized_paths = [_safe_asset_relative(item.get("path")) for item in raw_candidates]
    path_counts = Counter(path.casefold() for path in normalized_paths if path is not None)
    reference_ids, reference_paths, reference_sources, scan_errors = _canonical_references(
        project_path
    )
    staging_error = _inspect_cleanup_staging_path(project_path)

    eligible: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    for candidate, normalized_path in zip(raw_candidates, normalized_paths, strict=True):
        candidate_id = str(candidate.get("candidate_id") or "")
        status_value = candidate.get("status")
        status_text = str(status_value or "").strip()
        reasons: list[dict[str, Any]] = []

        if status_text == "selected":
            reasons.append(_reason("status_selected", "Selected candidates are canonical media."))
        elif status_text in {"generated", "needs_review"}:
            reasons.append(
                _reason(
                    f"status_{status_text}",
                    f"{status_text} candidates remain active review material.",
                )
            )
        elif status_text not in ARTIFACT_STATUSES:
            reasons.append(
                _reason("unknown_status", f"Status `{status_text or '<missing>'}` is not recognized.")
            )
        elif status_text != "rejected":
            reasons.append(
                _reason("status_not_rejected", f"Status `{status_text}` is not rejected.")
            )

        if not candidate_id:
            reasons.append(_reason("missing_candidate_id", "Candidate has no ID."))
        elif id_counts[candidate_id] != 1:
            reasons.append(
                _reason(
                    "duplicate_manifest_candidate_id",
                    "Candidate ID is not unique in the manifest.",
                )
            )

        target, byte_count, path_error = _inspect_asset_path(
            project_path,
            str(candidate.get("path") or ""),
        )
        del target
        if path_error is not None:
            reasons.append(_reason(path_error, _path_error_message(path_error)))
        if normalized_path is not None and path_counts[normalized_path.casefold()] > 1:
            reasons.append(
                _reason(
                    "shared_path",
                    "More than one manifest candidate uses this asset path.",
                )
            )
        if candidate_id and candidate_id in reference_ids:
            reasons.append(
                _reason(
                    "canonical_reference",
                    "Canonical project state references this candidate ID.",
                    sources=sorted(reference_sources.get(f"id:{candidate_id}", set())),
                )
            )
        if normalized_path is not None and normalized_path.casefold() in reference_paths:
            reasons.append(
                _reason(
                    "canonical_reference",
                    "Canonical project state references this asset path.",
                    sources=sorted(
                        reference_sources.get(f"path:{normalized_path.casefold()}", set())
                    ),
                )
            )
        if scan_errors:
            reasons.append(
                _reason(
                    "canonical_scan_failed",
                    "Canonical references could not be checked completely.",
                    sources=scan_errors,
                )
            )
        if staging_error is not None:
            reasons.append(
                _reason(staging_error, _path_error_message(staging_error))
            )

        is_eligible = status_text == "rejected" and not reasons
        if is_eligible:
            reasons = [
                _reason(
                    "eligible_rejected_asset",
                    "Rejected, unreferenced, unique, project-local regular file.",
                )
            ]
        record = {
            "candidate_id": candidate_id,
            "asset_type": str(candidate.get("asset_type") or ""),
            "status": status_text,
            "path": normalized_path or str(candidate.get("path") or ""),
            "bytes": byte_count,
            "eligible": is_eligible,
            "reasons": _deduplicate_reasons(reasons),
        }
        (eligible if is_eligible else protected).append(record)

    return {
        "revision": project_revision(project_path),
        "candidate_count": len(raw_candidates),
        "eligible_count": len(eligible),
        "eligible_bytes": sum(int(item["bytes"]) for item in eligible),
        "protected_count": len(protected),
        "protected_bytes": sum(int(item["bytes"]) for item in protected),
        "eligible": eligible,
        "protected": protected,
        "scan_errors": scan_errors,
    }


def _requested_candidate_ids(values: object) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError("candidate_ids must be an explicit JSON-style array of IDs.")
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("Every cleanup candidate ID must be a non-empty trimmed string.")
        result.append(value)
    if not result:
        raise ValueError("At least one cleanup candidate ID is required.")
    duplicates = sorted(value for value, count in Counter(result).items() if count > 1)
    if duplicates:
        raise ValueError("Cleanup candidate IDs must be unique: " + ", ".join(duplicates))
    return result


def _canonical_references(
    project_path: Path,
) -> tuple[set[str], set[str], dict[str, set[str]], list[str]]:
    candidate_ids: set[str] = set()
    paths: set[str] = set()
    sources: dict[str, set[str]] = defaultdict(set)
    errors: list[str] = []

    def add_id(value: object, source: str) -> None:
        if isinstance(value, str) and value.strip():
            candidate_id = value.strip()
            candidate_ids.add(candidate_id)
            sources[f"id:{candidate_id}"].add(source)

    def add_path(value: object, source: str) -> None:
        if not isinstance(value, str):
            return
        for part in value.replace(";", ",").replace("\n", ",").split(","):
            relative = _safe_asset_relative(part.strip())
            if relative is None:
                continue
            key = relative.casefold()
            paths.add(key)
            sources[f"path:{key}"].add(source)

    for filename, (id_fields, path_fields) in _CANONICAL_CSV_FIELDS.items():
        path = project_path / filename
        if path.is_symlink():
            errors.append(f"{filename}:symlink")
            continue
        if not path.exists():
            continue
        try:
            with path.open("r", encoding="utf-8", newline="") as file:
                for row_number, row in enumerate(csv.DictReader(file), start=2):
                    for field in id_fields:
                        add_id(row.get(field), f"{filename}:{row_number}:{field}")
                    for field in path_fields:
                        add_path(row.get(field), f"{filename}:{row_number}:{field}")
        except (OSError, UnicodeError, csv.Error) as exc:
            errors.append(f"{filename}:{type(exc).__name__}")

    def walk(value: object, source: str, key: str = "") -> None:
        normalized_key = key.lower()
        if isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, f"{source}.{child_key}", str(child_key))
            return
        if isinstance(value, list):
            if normalized_key.endswith("candidate_ids"):
                for item in value:
                    add_id(item, source)
            for index, child in enumerate(value):
                walk(child, f"{source}[{index}]", key)
            return
        if normalized_key.endswith("candidate_id"):
            add_id(value, source)
        add_path(value, source)

    for filename in _CANONICAL_JSON_FILES:
        path = project_path / filename
        if path.is_symlink():
            errors.append(f"{filename}:symlink")
            continue
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            errors.append(f"{filename}:{type(exc).__name__}")
            continue
        walk(payload, filename)

    return candidate_ids, paths, sources, sorted(set(errors))


def _safe_asset_relative(value: object) -> str | None:
    text = str(value or "").strip().replace("\\", "/")
    if not text or "\x00" in text:
        return None
    relative = PurePosixPath(text)
    if (
        relative.is_absolute()
        or len(relative.parts) < 2
        or relative.parts[0] != "assets"
        or any(part in {"", ".", ".."} for part in relative.parts)
        or relative.parts[1].casefold() == ".cleanup-staging"
    ):
        return None
    return relative.as_posix()


def _inspect_asset_path(
    project_path: Path,
    value: object,
) -> tuple[Path | None, int, str | None]:
    relative = _safe_asset_relative(value)
    if relative is None:
        return None, 0, "unsafe_asset_path"
    root = _lexical_absolute(project_path)
    target = root.joinpath(*PurePosixPath(relative).parts)
    current = root
    parts = PurePosixPath(relative).parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            facts = os.lstat(current)
        except FileNotFoundError:
            return None, 0, "missing_asset_file"
        except OSError:
            return None, 0, "asset_path_unreadable"
        if stat.S_ISLNK(facts.st_mode):
            return None, 0, "symlink_asset_path"
        if _is_link_or_reparse(current, facts):
            return None, 0, "reparse_asset_path"
        if index < len(parts) - 1 and not stat.S_ISDIR(facts.st_mode):
            return None, 0, "asset_parent_not_directory"
        if index == len(parts) - 1 and not stat.S_ISREG(facts.st_mode):
            return None, 0, "asset_not_regular_file"
    try:
        target.resolve(strict=True).relative_to((root / "assets").resolve(strict=True))
    except (OSError, ValueError):
        return None, 0, "unsafe_asset_path"
    return target, int(os.lstat(target).st_size), None


def _create_staging_transaction(project_path: Path) -> Path:
    root = _lexical_absolute(project_path)
    assets = root / "assets"
    try:
        assets_facts = os.lstat(assets)
    except OSError as exc:
        raise RuntimeError("Project assets directory is unavailable for cleanup staging.") from exc
    if (
        _is_link_or_reparse(assets, assets_facts)
        or not stat.S_ISDIR(assets_facts.st_mode)
    ):
        raise RuntimeError("Project assets directory must be a real local directory.")
    staging_root = assets / ".cleanup-staging"
    try:
        facts = os.lstat(staging_root)
    except FileNotFoundError:
        staging_root.mkdir()
        facts = os.lstat(staging_root)
    except OSError as exc:
        raise RuntimeError("Asset cleanup staging root cannot be inspected safely.") from exc
    if _is_link_or_reparse(staging_root, facts) or not stat.S_ISDIR(facts.st_mode):
        raise RuntimeError("Asset cleanup staging root is not a safe directory.")
    transaction = staging_root / f"cleanup-{uuid4().hex}"
    transaction.mkdir()
    _assert_safe_directory_chain(assets, transaction)
    return transaction


def _restore_staged_files(moved: list[tuple[Path, Path]], staging: Path) -> list[str]:
    errors: list[str] = []
    for source, staged in reversed(moved):
        try:
            _assert_safe_staged_file(staging, staged)
            if _path_lexically_exists(source):
                raise RuntimeError("original path was unexpectedly recreated")
            source.parent.mkdir(parents=True, exist_ok=True)
            _assert_safe_directory_chain(staging.parent.parent, source.parent)
            os.replace(staged, source)
        except Exception as exc:  # restoration diagnostics must retain every failure
            errors.append(f"{source}: {exc}")
    try:
        _remove_empty_staging(staging)
    except Exception as exc:
        errors.append(f"{staging}: unsafe staging cleanup refused: {exc}")
    return errors


def _purge_staged_files(moved: list[tuple[Path, Path]], staging: Path) -> None:
    for _, staged in moved:
        _assert_safe_staged_file(staging, staged)
        staged.unlink()
    _remove_empty_staging(staging)


def _remove_empty_staging(staging: Path) -> None:
    if not _path_lexically_exists(staging):
        return
    _assert_safe_directory_chain(staging.parent.parent, staging)
    _remove_safe_empty_descendants(staging)
    try:
        staging.rmdir()
    except OSError:
        return
    try:
        staging.parent.rmdir()
    except OSError:
        pass


def _remove_safe_empty_descendants(directory: Path) -> None:
    """Remove only real empty directories without traversing reparse points."""

    try:
        with os.scandir(directory) as entries:
            children = list(entries)
    except OSError as exc:
        raise RuntimeError(f"Cleanup staging cannot be enumerated: {directory}") from exc
    for entry in children:
        child = Path(entry.path)
        try:
            facts = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise RuntimeError(f"Cleanup staging entry cannot be inspected: {child}") from exc
        if _is_link_or_reparse(child, facts):
            raise RuntimeError(f"Refusing to traverse unsafe cleanup staging entry: {child}")
        if not stat.S_ISDIR(facts.st_mode):
            continue
        _remove_safe_empty_descendants(child)
        try:
            child.rmdir()
        except OSError:
            pass


def _inspect_cleanup_staging_path(project_path: Path) -> str | None:
    """Reject an existing cleanup staging path unless every component is real.

    This is intentionally part of planning as well as execution.  A junction
    planted at ``assets/.cleanup-staging`` must never leave a plan looking safe
    and must never become the destination of a later same-volume move.
    """

    root = _lexical_absolute(project_path)
    assets = root / "assets"
    try:
        assets_facts = os.lstat(assets)
    except (FileNotFoundError, OSError):
        return "unsafe_cleanup_staging"
    if (
        _is_link_or_reparse(assets, assets_facts)
        or not stat.S_ISDIR(assets_facts.st_mode)
    ):
        return "unsafe_cleanup_staging"
    staging_root = assets / ".cleanup-staging"
    try:
        facts = os.lstat(staging_root)
    except FileNotFoundError:
        return None
    except OSError:
        return "unsafe_cleanup_staging"
    if _is_link_or_reparse(staging_root, facts) or not stat.S_ISDIR(facts.st_mode):
        return "unsafe_cleanup_staging"
    return None


def _assert_real_project_directory(project_path: Path) -> None:
    """Reject links in the complete lexical path before cleanup can touch it.

    Checking only the leaf is insufficient.  A real project directory reached
    through a linked ``projects`` parent or workspace ancestor would otherwise
    make cleanup operate on files outside the requested workspace.
    """

    absolute = _lexical_absolute(project_path)
    for current in reversed((absolute, *absolute.parents)):
        try:
            facts = os.lstat(current)
        except OSError as exc:
            raise ValueError(
                "Project directory and its ancestors are unavailable for asset cleanup."
            ) from exc
        if _is_link_or_reparse(current, facts) or not stat.S_ISDIR(facts.st_mode):
            raise ValueError(
                "Project directory and every ancestor must be safe real local directories."
            )


def _lexical_absolute(path: Path) -> Path:
    """Return an absolute normalized path without resolving filesystem links."""

    return Path(os.path.abspath(os.fspath(path)))


def _capture_manifest_snapshot(project_path: Path) -> _ManifestSnapshot:
    """Capture exact manifest contents and restorable metadata before mutation."""

    manifest_path = _lexical_absolute(project_path) / "asset_manifest.json"
    try:
        before = os.lstat(manifest_path)
    except OSError as exc:
        raise RuntimeError("Asset manifest cannot be snapshotted for cleanup.") from exc
    if _is_link_or_reparse(manifest_path, before) or not stat.S_ISREG(before.st_mode):
        raise RuntimeError("Asset manifest must be a safe real local file.")
    try:
        content = manifest_path.read_bytes()
        after = os.lstat(manifest_path)
    except OSError as exc:
        raise RuntimeError("Asset manifest cannot be snapshotted for cleanup.") from exc
    stable_fields = (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
        before.st_mode,
    )
    if stable_fields != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
        after.st_mode,
    ):
        raise RuntimeError("Asset manifest changed while its cleanup snapshot was read.")
    return _ManifestSnapshot(
        content=content,
        mode=stat.S_IMODE(before.st_mode),
        atime_ns=before.st_atime_ns,
        mtime_ns=before.st_mtime_ns,
    )


def _restore_manifest_snapshot(
    project_path: Path,
    snapshot: _ManifestSnapshot,
) -> None:
    """Atomically restore manifest bytes, then restore its durable metadata."""

    _assert_real_project_directory(project_path)
    manifest_path = _lexical_absolute(project_path) / "asset_manifest.json"
    try:
        current = os.lstat(manifest_path)
    except FileNotFoundError:
        current = None
    except OSError as exc:
        raise RuntimeError("Asset manifest rollback target cannot be inspected.") from exc
    if current is not None and (
        _is_link_or_reparse(manifest_path, current)
        or not stat.S_ISREG(current.st_mode)
    ):
        raise RuntimeError("Asset manifest rollback target is not a safe regular file.")
    atomic_write_bytes(manifest_path, snapshot.content)
    os.chmod(manifest_path, snapshot.mode)
    os.utime(
        manifest_path,
        ns=(snapshot.atime_ns, snapshot.mtime_ns),
    )


def _is_link_or_reparse(path: Path, facts: os.stat_result) -> bool:
    """Return true for symlinks and Windows name-surrogate/reparse entries.

    ``Path.is_symlink`` alone is insufficient on Windows: directory junctions
    are directories according to ``lstat``.  Check both the native file
    attribute and ``Path.is_junction`` (when provided by the runtime).  Any
    inspection failure is treated as unsafe.
    """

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


def _assert_safe_directory_chain(base: Path, directory: Path) -> None:
    """Validate a contained directory and every component below ``base``."""

    try:
        relative = directory.relative_to(base)
    except ValueError as exc:
        raise RuntimeError(f"Directory is outside the cleanup root: {directory}") from exc
    current = base
    for part in (".", *relative.parts):
        if part != ".":
            current = current / part
        try:
            facts = os.lstat(current)
        except OSError as exc:
            raise RuntimeError(f"Cleanup directory cannot be inspected: {current}") from exc
        if _is_link_or_reparse(current, facts) or not stat.S_ISDIR(facts.st_mode):
            raise RuntimeError(f"Cleanup directory is not a safe real directory: {current}")


def _assert_safe_staged_file(staging: Path, staged: Path) -> None:
    assets = staging.parent.parent
    _assert_safe_directory_chain(assets, staged.parent)
    try:
        facts = os.lstat(staged)
    except OSError as exc:
        raise RuntimeError(f"Staged file is missing or cannot be inspected: {staged}") from exc
    if _is_link_or_reparse(staged, facts) or not stat.S_ISREG(facts.st_mode):
        raise RuntimeError(f"Refusing to use an unsafe staged path: {staged}")


def _path_lexically_exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _path_error_message(code: str) -> str:
    return {
        "unsafe_asset_path": "Candidate path is not a safe project-local assets path.",
        "missing_asset_file": "Candidate asset file is missing.",
        "asset_path_unreadable": "Candidate asset path cannot be inspected safely.",
        "symlink_asset_path": "Candidate path or one of its parents is a symlink.",
        "reparse_asset_path": "Candidate path or one of its parents is a reparse point or junction.",
        "unsafe_cleanup_staging": "Asset cleanup staging is not a safe real local directory.",
        "asset_parent_not_directory": "Candidate asset parent is not a directory.",
        "asset_not_regular_file": "Candidate path is not a regular file.",
    }.get(code, "Candidate asset path is not eligible for cleanup.")


def _reason(code: str, message: str, **details: object) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _deduplicate_reasons(reasons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for reason in reasons:
        key = (str(reason.get("code") or ""), json.dumps(reason, sort_keys=True))
        if key not in seen:
            seen.add(key)
            result.append(reason)
    return result
