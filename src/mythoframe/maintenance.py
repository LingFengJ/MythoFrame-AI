"""Safe maintenance operations for the rebuildable runtime ledger and temp files."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from mythoframe.bundle import LEDGER_PATH, SUPPORTED_BUNDLE_VERSIONS
from mythoframe.jobs import SCHEMA_VERSION, JobStore
from mythoframe.project import slugify
from mythoframe.storage import project_lock


BACKUP_DIR = Path(".mythoframe/backups")
MAX_LEDGER_MEMBER_BYTES = 64 * 1024 * 1024
DEFAULT_STALE_AGE_SECONDS = 24 * 3600
_ATOMIC_TEMP = re.compile(r"^\.[^/\\]+\.[A-Za-z0-9_-]{6,}\.tmp$")
_RENDER_TEMP = re.compile(r"^\..+\.rendering(?:\.[A-Za-z0-9]{1,12})?$")
_MAINTENANCE_LOCK = threading.RLock()
_REQUIRED_SCHEMA: dict[str, set[str]] = {
    "jobs": {
        "id",
        "project_slug",
        "provider",
        "state",
        "input_json",
        "settings_json",
        "requires_approval",
        "estimated_cost_amount",
        "cost_currency",
        "actual_cost_amount",
        "approved_utc",
        "approval_consumed_utc",
        "remote_id",
        "stage",
        "model",
        "submitted_utc",
        "submission_started_utc",
        "is_archived",
        "submission_uncertain",
        "approval_batch_id",
    },
    "job_events": {"id", "job_id", "event_type", "state"},
    "job_attempts": {"id", "job_id", "attempt_number", "state"},
    "approval_batches": {
        "id",
        "project_slug",
        "provider",
        "model",
        "stage",
        "job_ids_json",
        "candidate_total",
        "currency",
        "total_ceiling_amount",
        "scope_hash",
        "approval_token_hash",
        "approval_expires_at",
        "consumed_utc",
    },
}


def backup_runtime(workspace_root: Path, *, reason: str = "manual") -> dict[str, Any]:
    """Create and verify a consistent timestamped SQLite backup."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        JobStore(root).migrate()
        return _backup_runtime_locked(root, reason=reason)


def runtime_maintenance_status(workspace_root: Path) -> dict[str, Any]:
    """Inspect the live ledger and verified restore points without mutating them."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        store = JobStore(root)
        store.migrate()
        live = _inspect_database(store.path)
        backup_dir = root / BACKUP_DIR
        _ensure_safe_directory(root, backup_dir)
        backups: list[dict[str, Any]] = []
        invalid_backups: list[dict[str, str]] = []
        for path in sorted(backup_dir.glob("runtime-*.sqlite3"), reverse=True):
            if _is_link(path) or not path.is_file():
                invalid_backups.append({"name": path.name, "error": "Not a regular backup file."})
                continue
            try:
                inspection = _inspect_database(path)
            except (OSError, ValueError) as exc:
                invalid_backups.append({"name": path.name, "error": str(exc)})
                continue
            backups.append(
                {
                    "name": path.name,
                    "relative_path": path.relative_to(root).as_posix(),
                    "modified_utc": datetime.fromtimestamp(
                        path.stat().st_mtime, timezone.utc
                    ).isoformat(),
                    **inspection,
                }
            )
        return {
            "operation": "runtime_maintenance_status",
            "status": "ready",
            "live": live,
            "backups": backups,
            "invalid_backups": invalid_backups,
            "backup_directory": BACKUP_DIR.as_posix(),
        }


def restore_runtime(workspace_root: Path, backup_path: Path) -> dict[str, Any]:
    """Restore an explicitly selected verified backup after preserving live state."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        store = JobStore(root)
        store.migrate()
        source = _constrained_backup_path(root, backup_path)
        source_inspection = _inspect_database(source)
        pre_restore = _backup_runtime_locked(root, reason="pre-restore")
        rolled_back = False
        try:
            _assert_safe_live_runtime(root)
            _copy_database(source, store.path)
            _assert_safe_live_runtime(root)
            quarantine = _quarantine_restored_nonterminal_jobs(store.path)
            restored_inspection = _inspect_database(store.path)
        except Exception:
            rolled_back = True
            _assert_safe_live_runtime(root)
            _copy_database(Path(pre_restore["backup_path"]), store.path)
            _inspect_database(store.path)
            raise
        return {
            "operation": "restore_runtime",
            "status": "complete",
            "restored_from": str(source),
            "restored_from_relative": source.relative_to(root).as_posix(),
            "pre_restore_backup": pre_restore,
            "schema_version": restored_inspection["schema_version"],
            "integrity": restored_inspection["integrity"],
            "jobs": restored_inspection["jobs"],
            "events": restored_inspection["events"],
            "attempts": restored_inspection["attempts"],
            "approval_batches": restored_inspection["approval_batches"],
            "quarantined_jobs": quarantine["jobs"],
            "quarantined_job_ids": quarantine["job_ids"],
            "source_bytes": source_inspection["bytes"],
            "rolled_back": rolled_back,
        }


def rebuild_runtime(workspace_root: Path) -> dict[str, Any]:
    """Rebuild the live ledger from inert histories embedded in project bundles."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        live_store = JobStore(root)
        live_store.migrate()
        pre_rebuild = _backup_runtime_locked(root, reason="pre-rebuild")
        artifacts, artifact_errors, ignored_artifacts = _discover_bundle_ledgers(root)

        rebuild_parent = root / ".mythoframe" / "rebuild"
        _ensure_safe_directory(root, rebuild_parent)
        rebuild_root = rebuild_parent / uuid.uuid4().hex
        rebuild_root.mkdir(parents=False, exist_ok=False)
        prepared_store = JobStore(rebuild_root)
        imported: list[dict[str, Any]] = []
        try:
            prepared_store.migrate()
            for artifact in artifacts:
                result = prepared_store.import_project_ledger(
                    artifact["ledger"],
                    target_slug=artifact["project_slug"],
                )
                imported.append(
                    {
                        "artifact": artifact["relative_path"],
                        "project_slug": artifact["project_slug"],
                        "jobs": int(result["jobs"]),
                        "events": int(result["events"]),
                        "attempts": int(result["attempts"]),
                    }
                )
            prepared_inspection = _inspect_database(prepared_store.path)
            try:
                _copy_database(prepared_store.path, live_store.path)
                live_inspection = _inspect_database(live_store.path)
            except Exception:
                _copy_database(Path(pre_rebuild["backup_path"]), live_store.path)
                _inspect_database(live_store.path)
                raise
        finally:
            _remove_rebuild_workspace(rebuild_root, rebuild_parent)

        if imported:
            history_status = "bundle_ledgers_imported"
        elif artifact_errors:
            history_status = "no_valid_artifacts_clean_schema"
        else:
            history_status = "none_found_clean_schema"
        return {
            "operation": "rebuild_runtime",
            "status": "complete",
            "pre_rebuild_backup": pre_rebuild,
            "history_source_status": history_status,
            "imported_histories": imported,
            "artifact_errors": artifact_errors,
            "ignored_artifacts": ignored_artifacts,
            "prepared_jobs": prepared_inspection["jobs"],
            "jobs": live_inspection["jobs"],
            "events": live_inspection["events"],
            "attempts": live_inspection["attempts"],
            "approval_batches": live_inspection["approval_batches"],
            "schema_version": live_inspection["schema_version"],
            "integrity": live_inspection["integrity"],
            "all_imported_jobs_archived": True,
        }


def plan_stale_temporary_cleanup(
    workspace_root: Path,
    *,
    max_age_seconds: float = DEFAULT_STALE_AGE_SECONDS,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Return an exact, confirmation-tokened plan without deleting anything."""

    root = _safe_workspace_root(workspace_root)
    return _plan_cleanup(root, max_age_seconds=max_age_seconds, now_epoch=now_epoch)


def cleanup_stale_temporary_files(
    workspace_root: Path,
    *,
    max_age_seconds: float = DEFAULT_STALE_AGE_SECONDS,
    now_epoch: float | None = None,
    confirm: bool = False,
    confirmation_token: str = "",
) -> dict[str, Any]:
    """Plan cleanup by default; delete only an explicitly confirmed exact plan."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        plan = _plan_cleanup(
            root,
            max_age_seconds=max_age_seconds,
            now_epoch=now_epoch,
        )
        if not confirm:
            return {
                **plan,
                "operation": "cleanup_stale_temporary_files",
                "status": "dry_run",
                "dry_run": True,
                "confirmed": False,
                "removed": [],
                "removed_count": 0,
                "removed_bytes": 0,
            }
        if not confirmation_token or not hmac.compare_digest(
            confirmation_token,
            str(plan["confirmation_token"]),
        ):
            raise ValueError(
                "Cleanup confirmation token does not match the current dry-run plan; "
                "review a fresh plan before confirming."
            )

        protected = _protected_asset_paths(root)
        removed: list[str] = []
        skipped_changed: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        removed_bytes = 0
        for entry in plan["candidates"]:
            relative = Path(str(entry["path"]))
            target = root.joinpath(*relative.parts)
            key = _path_key(target)
            try:
                stat = target.stat(follow_symlinks=False)
            except FileNotFoundError:
                skipped_changed.append({"path": entry["path"], "reason": "already_missing"})
                continue
            if _is_link(target) or key in protected:
                skipped_changed.append({"path": entry["path"], "reason": "protected_or_link"})
                continue
            category = _classify_temp(relative)
            if (
                category != entry["category"]
                or stat.st_size != entry["bytes"]
                or stat.st_mtime_ns != entry["mtime_ns"]
            ):
                skipped_changed.append({"path": entry["path"], "reason": "changed_after_plan"})
                continue
            try:
                target.unlink()
            except OSError as exc:
                failed.append({"path": entry["path"], "reason": str(exc)})
                continue
            removed.append(str(entry["path"]))
            removed_bytes += int(entry["bytes"])
        return {
            **plan,
            "operation": "cleanup_stale_temporary_files",
            "status": "complete" if not failed else "partial",
            "dry_run": False,
            "confirmed": True,
            "removed": removed,
            "removed_count": len(removed),
            "removed_bytes": removed_bytes,
            "skipped_changed": skipped_changed,
            "failed": failed,
        }


# Explicit long-form aliases for callers that prefer operation names.
backup_runtime_database = backup_runtime
restore_runtime_database = restore_runtime
rebuild_runtime_ledger = rebuild_runtime


@contextmanager
def workspace_mutation_guard(workspace_root: Path) -> Iterator[None]:
    """Serialize dashboard mutations with runtime replacement across processes."""

    with _maintenance_guard(_safe_workspace_root(workspace_root)):
        yield


def active_runtime_job_count(workspace_root: Path) -> int:
    """Count every runnable nonterminal job without a UI pagination limit."""

    root = _safe_workspace_root(workspace_root)
    with _maintenance_guard(root):
        store = JobStore(root)
        store.migrate()
        uri = store.path.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as connection:
            return int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM jobs
                    WHERE is_archived = 0
                      AND state IN (
                        'queued', 'awaiting_approval', 'running', 'waiting_external',
                        'waiting_for_user', 'collecting'
                      )
                    """
                ).fetchone()[0]
            )


@contextmanager
def _maintenance_guard(root: Path) -> Iterator[None]:
    root = _safe_workspace_root(root)
    runtime = root / ".mythoframe"
    _ensure_safe_directory(root, runtime)
    _assert_safe_live_runtime(root)
    lock_root = runtime / "maintenance"
    _ensure_safe_directory(root, lock_root)
    with _MAINTENANCE_LOCK:
        with project_lock(lock_root, timeout=30.0):
            # Re-check after acquiring the cross-process lock.  The first
            # check prevents the lock acquisition itself from traversing a
            # reparse runtime path; this second check closes the ordinary
            # check/use window before any JobStore migration or SQLite write.
            _assert_safe_live_runtime(root)
            yield


def _backup_runtime_locked(root: Path, *, reason: str) -> dict[str, Any]:
    store = JobStore(root)
    store.migrate()
    backup_dir = root / BACKUP_DIR
    _ensure_safe_directory(root, backup_dir)
    safe_reason = re.sub(r"[^a-z0-9_-]+", "-", reason.strip().lower()).strip("-")
    safe_reason = safe_reason[:48] or "maintenance"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = backup_dir / f"runtime-{stamp}-{safe_reason}.sqlite3"
    if destination.exists():
        destination = backup_dir / f"runtime-{stamp}-{safe_reason}-{uuid.uuid4().hex[:8]}.sqlite3"
    try:
        _copy_database(store.path, destination, destination_must_not_exist=True)
        inspection = _inspect_database(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return {
        "operation": "backup_runtime",
        "status": "complete",
        "reason": safe_reason,
        "backup_path": str(destination),
        "relative_path": destination.relative_to(root).as_posix(),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "schema_version": inspection["schema_version"],
        "integrity": inspection["integrity"],
        "bytes": inspection["bytes"],
        "jobs": inspection["jobs"],
        "events": inspection["events"],
        "attempts": inspection["attempts"],
        "approval_batches": inspection["approval_batches"],
    }


def _quarantine_restored_nonterminal_jobs(path: Path) -> dict[str, Any]:
    """Make restored replayable work inert before a worker can see the ledger.

    A backup is historical state, not a command to repeat work. Archiving the
    interrupted records prevents ordinary retry and paid-batch approval paths
    from replaying them; a user must create and review a fresh job instead.
    Paid failed/cancelled records are also quarantined because a consumed
    approval may otherwise authorize an apparently safe retry after restore.
    Provider identifiers and submission-uncertainty fields are intentionally
    left untouched for reconciliation/audit history.
    """

    now = datetime.now(timezone.utc).isoformat()
    message = (
        "Restored historical in-flight work was quarantined and cannot be replayed. "
        "Create a fresh user-reviewed job (and fresh paid approval, when applicable)."
    )
    with closing(sqlite3.connect(path, timeout=30.0)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        candidate_rows = connection.execute(
            """
            SELECT id, state, remote_id, submission_uncertain, requires_approval,
                   approval_batch_id, approved_utc, approval_consumed_utc,
                   estimated_cost_amount, actual_cost_amount, input_json, settings_json
            FROM jobs
            WHERE is_archived = 0
              AND state IN (
                'queued', 'awaiting_approval', 'running', 'waiting_external',
                'waiting_for_user', 'collecting', 'interrupted', 'failed', 'cancelled'
              )
            ORDER BY created_utc, id
            """
        ).fetchall()
        rows = [
            row
            for row in candidate_rows
            if str(row["state"]) not in {"failed", "cancelled"}
            or _restored_terminal_job_is_paid(row)
        ]
        unconsumed_batch_ids = {
            str(row["id"])
            for row in connection.execute(
                "SELECT id FROM approval_batches WHERE consumed_utc = ''"
            ).fetchall()
        }
        if unconsumed_batch_ids:
            placeholders = ", ".join("?" for _ in unconsumed_batch_ids)
            connection.execute(
                f"""
                UPDATE approval_batches
                SET approval_token_hash = '', approval_expires_at = 0, updated_utc = ?
                WHERE id IN ({placeholders}) AND consumed_utc = ''
                """,
                (now, *sorted(unconsumed_batch_ids)),
            )
        for row in rows:
            previous_state = str(row["state"])
            batch_id = str(row["approval_batch_id"] or "")
            if batch_id in unconsumed_batch_ids:
                # A restored pending token must never remain actionable. Closing
                # the durable batch and cancelling every member preserves the
                # exact scope while requiring a fresh user-reviewed job.
                quarantined_state = "cancelled"
            else:
                quarantined_state = (
                    previous_state
                    if previous_state in {"failed", "cancelled"}
                    else "interrupted"
                )
            connection.execute(
                """
                UPDATE jobs
                SET state = ?, is_archived = 1,
                    lease_owner = '', lease_expires_at = NULL,
                    approval_token_hash = '', approval_expires_at = NULL,
                    error = CASE WHEN error = '' THEN ? ELSE error || '\n' || ? END,
                    updated_utc = ?
                WHERE id = ?
                """,
                (quarantined_state, message, message, now, row["id"]),
            )
            connection.execute(
                """
                UPDATE job_attempts
                SET state = 'interrupted',
                    error = CASE WHEN error = '' THEN ? ELSE error || '\n' || ? END,
                    completed_utc = ?
                WHERE job_id = ? AND completed_utc = ''
                """,
                (message, message, now, row["id"]),
            )
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, event_type, state, payload_json, created_utc
                ) VALUES (?, 'restore_quarantined', ?, ?, ?)
                """,
                (
                    row["id"],
                    quarantined_state,
                    json.dumps(
                        {
                            "previous_state": previous_state,
                            "remote_id_preserved": bool(str(row["remote_id"] or "")),
                            "submission_uncertainty_preserved": bool(
                                row["submission_uncertain"]
                            ),
                            "paid_approval_required_for_fresh_job": bool(
                                row["requires_approval"]
                            ),
                            "approval_batch_closed": bool(
                                batch_id and batch_id in unconsumed_batch_ids
                            ),
                            "runnable": False,
                        },
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
        connection.commit()
    return {"jobs": len(rows), "job_ids": [str(row["id"]) for row in rows]}


def _restored_terminal_job_is_paid(row: sqlite3.Row) -> bool:
    if (
        bool(row["requires_approval"])
        or str(row["approval_batch_id"] or "")
        or str(row["approved_utc"] or "")
        or str(row["approval_consumed_utc"] or "")
        or (
            row["estimated_cost_amount"] is not None
            and float(row["estimated_cost_amount"]) > 0
        )
        or (
            row["actual_cost_amount"] is not None
            and float(row["actual_cost_amount"]) > 0
        )
    ):
        return True
    for field in ("input_json", "settings_json"):
        try:
            payload = json.loads(str(row[field] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            # A malformed historical row must not regain a retry path.
            return True
        if not isinstance(payload, dict):
            return True
        if payload.get("paid"):
            return True
    return False


def _copy_database(
    source: Path,
    destination: Path,
    *,
    destination_must_not_exist: bool = False,
) -> None:
    try:
        source_facts = os.lstat(source)
    except OSError as exc:
        raise ValueError(f"Database source cannot be inspected safely: {source}") from exc
    if _is_link_or_reparse(source, source_facts) or not stat.S_ISREG(source_facts.st_mode):
        raise ValueError(f"Database source must be a real local file: {source}")
    try:
        destination_facts = os.lstat(destination)
    except FileNotFoundError:
        destination_facts = None
    except OSError as exc:
        raise ValueError(
            f"Database destination cannot be inspected safely: {destination}"
        ) from exc
    if destination_facts is not None:
        if destination_must_not_exist:
            raise FileExistsError(f"Database destination already exists: {destination}")
        if (
            _is_link_or_reparse(destination, destination_facts)
            or not stat.S_ISREG(destination_facts.st_mode)
        ):
            raise ValueError(f"Database destination must be a real local file: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True, timeout=30.0)) as source_db:
        with closing(sqlite3.connect(destination, timeout=30.0)) as destination_db:
            destination_db.execute("PRAGMA busy_timeout = 30000")
            source_db.backup(destination_db)
            destination_db.commit()
    with closing(sqlite3.connect(destination, timeout=30.0)) as destination_db:
        destination_db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _validate_approval_batch_relationships(connection: sqlite3.Connection) -> None:
    """Validate schema-v5 paid approval scope and durable job membership."""

    batches = connection.execute(
        """
        SELECT id, project_slug, provider, model, stage, job_ids_json,
               candidate_total, currency, total_ceiling_amount, scope_hash,
               approval_token_hash, approval_expires_at, consumed_utc
        FROM approval_batches
        ORDER BY id
        """
    ).fetchall()
    jobs = connection.execute(
        """
        SELECT id, project_slug, provider, state, input_json, requires_approval,
               estimated_cost_amount, cost_currency, approved_utc,
               approval_consumed_utc, remote_id, stage, model, submitted_utc,
               submission_started_utc, submission_uncertain, is_archived,
               approval_batch_id
        FROM jobs
        ORDER BY id
        """
    ).fetchall()
    batch_by_id = {str(row["id"]): row for row in batches}
    jobs_by_id = {str(row["id"]): row for row in jobs}

    for job in jobs:
        batch_id = str(job["approval_batch_id"] or "")
        if batch_id and batch_id not in batch_by_id:
            raise ValueError(
                f"Runtime approval relationship is dangling: job {job['id']} "
                f"references missing batch {batch_id}."
            )

    for batch in batches:
        batch_id = str(batch["id"] or "")
        if not batch_id:
            raise ValueError("Runtime approval batch has an empty id.")
        scope = _approval_scope_for_inspection(batch)
        scoped_ids = set(scope["job_ids"])
        linked_ids = {
            str(job["id"])
            for job in jobs
            if str(job["approval_batch_id"] or "") == batch_id
        }
        if linked_ids != scoped_ids:
            missing_links = sorted(scoped_ids - linked_ids)
            extra_links = sorted(linked_ids - scoped_ids)
            details: list[str] = []
            if missing_links:
                details.append("scope-only jobs: " + ", ".join(missing_links))
            if extra_links:
                details.append("unscoped linked jobs: " + ", ".join(extra_links))
            raise ValueError(
                f"Runtime approval batch {batch_id} membership does not match "
                f"jobs.approval_batch_id ({'; '.join(details)})."
            )

        candidate_total = 0
        estimated_costs: list[float] = []
        consumed_utc = str(batch["consumed_utc"] or "")
        batch_status = _approval_batch_lifecycle_for_inspection(batch)
        for job_id in scope["job_ids"]:
            job = jobs_by_id.get(job_id)
            if job is None:
                raise ValueError(
                    f"Runtime approval batch {batch_id} references missing job {job_id}."
                )
            if not bool(job["requires_approval"]):
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} is not marked "
                    "as approval-required paid work."
                )
            for field in ("project_slug", "provider", "model", "stage"):
                if str(job[field]) != scope[field]:
                    raise ValueError(
                        f"Runtime approval batch {batch_id} job {job_id} does not "
                        f"match scope field {field}."
                    )
            if str(job["cost_currency"] or "").upper() != scope["currency"]:
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} has a "
                    "different cost currency."
                )
            raw_cost = job["estimated_cost_amount"]
            if raw_cost is None:
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} has no cost estimate."
                )
            cost = float(raw_cost)
            if not math.isfinite(cost) or cost < 0:
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} has an invalid "
                    "cost estimate."
                )
            estimated_costs.append(cost)
            try:
                payload = json.loads(str(job["input_json"]))
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} has malformed input JSON."
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} input must be an object."
                )
            candidate_count = payload.get("candidate_count")
            if (
                isinstance(candidate_count, bool)
                or not isinstance(candidate_count, int)
                or candidate_count < 1
            ):
                raise ValueError(
                    f"Runtime approval batch {batch_id} job {job_id} has an invalid "
                    "candidate count."
                )
            candidate_total += candidate_count

            state = str(job["state"])
            if batch_status == "approved":
                if state == "awaiting_approval":
                    raise ValueError(
                        f"Consumed runtime approval batch {batch_id} still has "
                        f"awaiting job {job_id}."
                    )
                if (
                    str(job["approval_consumed_utc"] or "") != consumed_utc
                    or str(job["approved_utc"] or "") != consumed_utc
                ):
                    raise ValueError(
                        f"Consumed runtime approval batch {batch_id} job {job_id} "
                        "does not carry the matching consumed approval."
                    )
                if bool(job["is_archived"]) and not _has_restore_quarantine_evidence(
                    connection,
                    job,
                    allowed_previous_states=frozenset(
                        {
                            "queued",
                            "running",
                            "waiting_external",
                            "waiting_for_user",
                            "collecting",
                            "interrupted",
                            "failed",
                            "cancelled",
                        }
                    ),
                ):
                    raise ValueError(
                        f"Consumed runtime approval batch {batch_id} job {job_id} "
                        "is archived without verified restore-quarantine history."
                    )
            elif batch_status == "cancelled":
                archived = bool(job["is_archived"])
                if state != "cancelled" or (
                    archived
                    and not _has_restore_quarantine_evidence(
                        connection,
                        job,
                        allowed_previous_states=frozenset(
                            {"awaiting_approval", "cancelled"}
                        ),
                    )
                ):
                    raise ValueError(
                        f"Cancelled runtime approval batch {batch_id} job {job_id} "
                        f"has invalid state {state} or unverified archive history."
                    )
                if (
                    str(job["approved_utc"] or "")
                    or str(job["approval_consumed_utc"] or "")
                    or str(job["remote_id"] or "")
                    or str(job["submitted_utc"] or "")
                    or str(job["submission_started_utc"] or "")
                    or bool(job["submission_uncertain"])
                ):
                    raise ValueError(
                        f"Cancelled runtime approval batch {batch_id} job {job_id} "
                        "contains approval or provider-submission evidence."
                    )
            else:
                if state != "awaiting_approval" or bool(job["is_archived"]):
                    raise ValueError(
                        f"Pending runtime approval batch {batch_id} job {job_id} "
                        f"has invalid state {state} or is archived."
                    )
                if (
                    str(job["approved_utc"] or "")
                    or str(job["approval_consumed_utc"] or "")
                    or str(job["remote_id"] or "")
                    or str(job["submitted_utc"] or "")
                    or str(job["submission_started_utc"] or "")
                    or bool(job["submission_uncertain"])
                ):
                    raise ValueError(
                        f"Pending runtime approval batch {batch_id} job {job_id} "
                        "already has approval or provider-submission evidence."
                    )

        if candidate_total != scope["candidate_total"]:
            raise ValueError(
                f"Runtime approval batch {batch_id} candidate total does not match "
                "its durable jobs."
            )
        if round(math.fsum(estimated_costs), 6) != scope["total_ceiling_amount"]:
            raise ValueError(
                f"Runtime approval batch {batch_id} cost ceiling does not match "
                "its durable jobs."
            )


def _has_restore_quarantine_evidence(
    connection: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    allowed_previous_states: frozenset[str],
) -> bool:
    """Authenticate the one archived batch-member shape created by restore."""

    event = connection.execute(
        """
        SELECT state, payload_json
        FROM job_events
        WHERE job_id = ? AND event_type = 'restore_quarantined'
        ORDER BY id DESC
        LIMIT 1
        """,
        (job["id"],),
    ).fetchone()
    if event is None or str(event["state"]) != str(job["state"]):
        return False
    try:
        payload = json.loads(str(event["payload_json"] or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return bool(
        isinstance(payload, dict)
        and payload.get("runnable") is False
        and payload.get("paid_approval_required_for_fresh_job") is True
        and str(payload.get("previous_state") or "") in allowed_previous_states
    )


def _approval_scope_for_inspection(batch: sqlite3.Row) -> dict[str, Any]:
    """Parse and authenticate one immutable approval scope without mutating it."""

    batch_id = str(batch["id"] or "")
    try:
        raw_job_ids = json.loads(str(batch["job_ids_json"]))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Runtime approval batch {batch_id} has malformed job_ids_json."
        ) from exc
    if not isinstance(raw_job_ids, list) or not raw_job_ids or len(raw_job_ids) > 100:
        raise ValueError(
            f"Runtime approval batch {batch_id} job_ids_json must be a non-empty "
            "list of at most 100 jobs."
        )
    job_ids: list[str] = []
    for raw_job_id in raw_job_ids:
        if not isinstance(raw_job_id, str):
            raise ValueError(
                f"Runtime approval batch {batch_id} job_ids_json contains a non-string id."
            )
        job_id = raw_job_id.strip()
        if not job_id or job_id != raw_job_id or len(job_id) > 128:
            raise ValueError(
                f"Runtime approval batch {batch_id} job_ids_json contains an invalid id."
            )
        job_ids.append(job_id)
    if len(set(job_ids)) != len(job_ids):
        raise ValueError(
            f"Runtime approval batch {batch_id} job_ids_json contains duplicate jobs."
        )
    job_ids.sort()

    text_scope: dict[str, str] = {}
    for field in ("project_slug", "provider", "model", "stage"):
        raw = str(batch[field] or "")
        normalized = raw.strip()
        if not normalized or raw != normalized or len(normalized) > 128:
            raise ValueError(
                f"Runtime approval batch {batch_id} has invalid scope field {field}."
            )
        text_scope[field] = normalized

    candidate_total = batch["candidate_total"]
    if (
        not isinstance(candidate_total, int)
        or candidate_total < 1
        or candidate_total > 2000
    ):
        raise ValueError(
            f"Runtime approval batch {batch_id} has an invalid candidate total."
        )
    ceiling = round(float(batch["total_ceiling_amount"]), 6)
    if not math.isfinite(ceiling) or ceiling <= 0:
        raise ValueError(
            f"Runtime approval batch {batch_id} has an invalid cost ceiling."
        )
    raw_currency = str(batch["currency"] or "")
    currency = raw_currency.strip().upper()
    if (
        not currency
        or len(currency) > 12
        or raw_currency != currency
    ):
        raise ValueError(
            f"Runtime approval batch {batch_id} has an invalid currency."
        )
    _approval_batch_lifecycle_for_inspection(batch)

    scope = {
        **text_scope,
        "job_ids": job_ids,
        "candidate_total": candidate_total,
        "currency": currency,
        "total_ceiling_amount": ceiling,
    }
    expected_hash = hashlib.sha256(
        json.dumps(
            scope,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(str(batch["scope_hash"] or ""), expected_hash):
        raise ValueError(
            f"Runtime approval batch {batch_id} immutable scope hash does not match "
            "its fields."
        )
    return scope


def _approval_batch_lifecycle_for_inspection(batch: sqlite3.Row) -> str:
    """Authenticate the durable pending/approved/cancelled credential state."""

    batch_id = str(batch["id"] or "")
    expires_at = float(batch["approval_expires_at"])
    if not math.isfinite(expires_at) or expires_at < 0:
        raise ValueError(
            f"Runtime approval batch {batch_id} has an invalid approval expiration."
        )
    token_hash = str(batch["approval_token_hash"] or "")
    consumed_utc = str(batch["consumed_utc"] or "")
    if consumed_utc:
        if expires_at <= 0 or not token_hash:
            raise ValueError(
                f"Consumed runtime approval batch {batch_id} has invalid credential history."
            )
        return "approved"
    if expires_at == 0 and not token_hash:
        return "cancelled"
    if expires_at > 0 and token_hash:
        return "pending"
    raise ValueError(
        f"Runtime approval batch {batch_id} has inconsistent pending/cancelled credentials."
    )


def _inspect_database(path: Path) -> dict[str, Any]:
    if not path.is_file() or _is_link(path):
        raise ValueError(f"Runtime database is not a regular file: {path}")
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as connection:
            connection.row_factory = sqlite3.Row
            integrity_rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
            if integrity_rows != ["ok"]:
                raise ValueError("SQLite integrity check failed: " + "; ".join(integrity_rows[:5]))
            schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if schema_version != SCHEMA_VERSION:
                raise ValueError(
                    f"Runtime backup schema {schema_version} does not match supported schema {SCHEMA_VERSION}."
                )
            table_names = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            missing_tables = set(_REQUIRED_SCHEMA) - table_names
            if missing_tables:
                raise ValueError(
                    "Runtime database is missing table(s): " + ", ".join(sorted(missing_tables))
                )
            for table, required_columns in _REQUIRED_SCHEMA.items():
                columns = {
                    str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")
                }
                missing_columns = required_columns - columns
                if missing_columns:
                    raise ValueError(
                        f"Runtime database table {table} is missing column(s): "
                        + ", ".join(sorted(missing_columns))
                    )
            _validate_approval_batch_relationships(connection)
            counts = {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in _REQUIRED_SCHEMA
            }
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"Invalid SQLite runtime backup: {exc}") from exc
    return {
        "integrity": "ok",
        "schema_version": schema_version,
        "bytes": path.stat().st_size,
        "jobs": counts["jobs"],
        "events": counts["job_events"],
        "attempts": counts["job_attempts"],
        "approval_batches": counts["approval_batches"],
    }


def _constrained_backup_path(root: Path, supplied: Path) -> Path:
    backup_dir = root / BACKUP_DIR
    _ensure_safe_directory(root, backup_dir)
    raw = Path(supplied)
    candidate = raw if raw.is_absolute() else root / raw
    if _is_link(candidate):
        raise ValueError("Backup path cannot be a symlink or junction.")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Runtime backup does not exist: {candidate}") from exc
    try:
        resolved.relative_to(backup_dir.resolve(strict=True))
    except ValueError as exc:
        raise ValueError("Runtime restore path must be under .mythoframe/backups.") from exc
    _assert_no_link_components(backup_dir, resolved)
    if not resolved.is_file() or resolved.suffix.lower() != ".sqlite3":
        raise ValueError("Runtime backup must be a .sqlite3 regular file.")
    return resolved


def _discover_bundle_ledgers(
    root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, str]]]:
    bundles = root / "bundles"
    if not bundles.exists():
        return [], [], []
    if _is_link(bundles) or not bundles.is_dir():
        return [], [{"artifact": "bundles", "error": "Bundle directory is not a safe directory."}], []
    valid: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for path in sorted(bundles.iterdir(), key=lambda item: item.name):
        if path.suffixes[-2:] != [".mythoframe", ".zip"]:
            continue
        relative = path.relative_to(root).as_posix()
        if _is_link(path) or not path.is_file():
            errors.append({"artifact": relative, "error": "Artifact is not a regular file."})
            continue
        try:
            with zipfile.ZipFile(path, "r") as archive:
                manifest_raw = archive.read("manifest.json")
                manifest = json.loads(manifest_raw.decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("Bundle manifest must be an object.")
                if manifest.get("bundle_version") not in SUPPORTED_BUNDLE_VERSIONS:
                    raise ValueError(f"Unsupported bundle version: {manifest.get('bundle_version')}")
                if int(manifest["bundle_version"]) < 2:
                    raise ValueError("Bundle has no archived execution ledger.")
                info = archive.getinfo(LEDGER_PATH)
                if info.file_size > MAX_LEDGER_MEMBER_BYTES:
                    raise ValueError("Archived execution ledger is too large.")
                ledger = json.loads(archive.read(info).decode("utf-8"))
                if not isinstance(ledger, dict):
                    raise ValueError("Archived execution ledger must be an object.")
                project_slug = slugify(str(manifest.get("project_slug") or ""))
                if slugify(str(ledger.get("project_slug") or "")) != project_slug:
                    raise ValueError("Bundle manifest and execution ledger project slugs differ.")
                if not bool(ledger.get("archived_only_on_import")):
                    raise ValueError("Execution ledger is not marked archived-only on import.")
                valid.append(
                    {
                        "path": path,
                        "relative_path": relative,
                        "project_slug": project_slug,
                        "created_utc": str(manifest.get("created_utc") or ""),
                        "ledger": ledger,
                    }
                )
        except (OSError, KeyError, ValueError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
            errors.append({"artifact": relative, "error": str(exc)})

    selected: dict[str, dict[str, Any]] = {}
    ignored: list[dict[str, str]] = []
    for artifact in valid:
        slug = artifact["project_slug"]
        current = selected.get(slug)
        rank = (artifact["created_utc"], artifact["relative_path"])
        if current is None or rank > (current["created_utc"], current["relative_path"]):
            if current is not None:
                ignored.append(
                    {"artifact": current["relative_path"], "reason": "superseded_by_newer_bundle"}
                )
            selected[slug] = artifact
        else:
            ignored.append(
                {"artifact": artifact["relative_path"], "reason": "superseded_by_newer_bundle"}
            )
    return [selected[key] for key in sorted(selected)], errors, ignored


def _remove_rebuild_workspace(rebuild_root: Path, rebuild_parent: Path) -> None:
    database_dir = rebuild_root / ".mythoframe"
    for name in ("runtime.sqlite3-wal", "runtime.sqlite3-shm", "runtime.sqlite3"):
        (database_dir / name).unlink(missing_ok=True)
    for directory in (database_dir, rebuild_root, rebuild_parent):
        try:
            directory.rmdir()
        except OSError:
            pass


def _plan_cleanup(
    root: Path,
    *,
    max_age_seconds: float,
    now_epoch: float | None,
) -> dict[str, Any]:
    if isinstance(max_age_seconds, bool):
        raise ValueError("max_age_seconds must be a non-negative number.")
    try:
        age = float(max_age_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_age_seconds must be a non-negative number.") from exc
    if age < 0:
        raise ValueError("max_age_seconds must be a non-negative number.")
    now = time.time() if now_epoch is None else float(now_epoch)
    cutoff = now - age
    protected = _protected_asset_paths(root)
    candidates: list[dict[str, Any]] = []
    skipped_links: list[str] = []
    for path, relative, stat in _walk_regular_files(root, skipped_links):
        category = _classify_temp(relative)
        if category is None or stat.st_mtime > cutoff or _path_key(path) in protected:
            continue
        candidates.append(
            {
                "path": relative.as_posix(),
                "category": category,
                "bytes": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "modified_utc": datetime.fromtimestamp(
                    stat.st_mtime, timezone.utc
                ).isoformat(),
            }
        )
    candidates.sort(key=lambda item: (item["category"], item["path"]))
    token_payload = [
        [item["path"], item["category"], item["bytes"], item["mtime_ns"]]
        for item in candidates
    ]
    token = hashlib.sha256(
        json.dumps(token_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "operation": "plan_stale_temporary_cleanup",
        "status": "planned",
        "dry_run": True,
        "max_age_seconds": age,
        "cutoff_utc": datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),
        "candidate_count": len(candidates),
        "candidate_bytes": sum(int(item["bytes"]) for item in candidates),
        "candidates": candidates,
        "confirmation_token": token,
        "skipped_links": sorted(set(skipped_links)),
        "scope": ["staging", "atomic_temp", "render_temp", "inbox"],
    }


def _walk_regular_files(
    root: Path,
    skipped_links: list[str],
) -> Iterator[tuple[Path, Path, os.stat_result]]:
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            path = Path(entry.path)
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if entry.is_symlink() or _is_link(path):
                skipped_links.append(relative.as_posix())
                continue
            if entry.is_dir(follow_symlinks=False):
                if _excluded_cleanup_directory(relative):
                    continue
                stack.append(path)
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            yield path, relative, stat


def _excluded_cleanup_directory(relative: Path) -> bool:
    parts = relative.parts
    if not parts:
        return False
    if parts[0] in {".git", ".tools", "node_modules", "__pycache__"}:
        return True
    if len(parts) >= 2 and parts[:2] in {
        (".mythoframe", "backups"),
        (".mythoframe", "maintenance"),
        (".mythoframe", "rebuild"),
    }:
        return True
    return False


def _classify_temp(relative: Path) -> str | None:
    parts = relative.parts
    if len(parts) >= 3 and parts[:2] == (".mythoframe", "staging"):
        return "staging"
    in_project_assets = len(parts) >= 4 and parts[0] == "projects" and parts[2] == "assets"
    if in_project_assets and len(parts) >= 5 and parts[3] == ".inbox":
        return "inbox"
    if _ATOMIC_TEMP.fullmatch(relative.name):
        return "atomic_temp"
    if in_project_assets and _RENDER_TEMP.fullmatch(relative.name):
        return "render_temp"
    return None


def _protected_asset_paths(root: Path) -> set[str]:
    protected: set[str] = set()
    projects = root / "projects"
    if not projects.is_dir() or _is_link(projects):
        return protected
    for project in projects.iterdir():
        if _is_link(project) or not project.is_dir():
            continue
        inbox = project / "assets" / ".inbox"
        has_inbox = inbox.exists() and inbox.is_dir() and not _is_link(inbox)
        manifest_path = project / "asset_manifest.json"
        if _is_link(manifest_path) or not manifest_path.is_file():
            if has_inbox:
                raise ValueError(
                    f"Temporary cleanup is blocked for {project.name}: "
                    "asset_manifest.json is missing or unsafe while assets/.inbox exists."
                )
            continue
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if has_inbox:
                raise ValueError(
                    f"Temporary cleanup is blocked for {project.name}: "
                    "asset_manifest.json is unreadable or malformed."
                ) from exc
            continue
        if not isinstance(payload, dict):
            if has_inbox:
                raise ValueError(
                    f"Temporary cleanup is blocked for {project.name}: "
                    "asset_manifest.json must contain an object."
                )
            continue
        candidates = payload.get("candidates", [])
        if not isinstance(candidates, list):
            if has_inbox:
                raise ValueError(
                    f"Temporary cleanup is blocked for {project.name}: "
                    "asset_manifest.json candidates must be a list."
                )
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                if has_inbox:
                    raise ValueError(
                        f"Temporary cleanup is blocked for {project.name}: "
                        "asset_manifest.json contains an invalid candidate."
                    )
                continue
            raw = str(candidate.get("path") or "").replace("\\", "/")
            relative = Path(raw)
            if not raw or relative.is_absolute() or relative.drive or ".." in relative.parts:
                if has_inbox:
                    raise ValueError(
                        f"Temporary cleanup is blocked for {project.name}: "
                        "asset_manifest.json contains an unsafe candidate path."
                    )
                continue
            protected.add(_path_key(project.joinpath(*relative.parts)))
    return protected


def _safe_workspace_root(workspace_root: Path) -> Path:
    """Return a lexical absolute root only when its complete chain is real.

    Resolving first would erase the evidence that the caller selected a
    symlink, junction, or other reparse-backed workspace and could make a
    destructive cleanup operate on that link's target.
    """

    root = Path(os.path.abspath(os.fspath(workspace_root)))
    for current in reversed((root, *root.parents)):
        try:
            facts = os.lstat(current)
        except OSError as exc:
            raise ValueError(
                "Workspace root and every ancestor must be available real local directories."
            ) from exc
        if _is_link_or_reparse(current, facts) or not stat.S_ISDIR(facts.st_mode):
            raise ValueError(
                "Workspace root and every ancestor must be safe real local directories."
            )
    return root


def _ensure_safe_directory(root: Path, directory: Path) -> None:
    try:
        directory.resolve(strict=False).relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Maintenance directory escapes workspace: {directory}") from exc
    current = root
    for part in directory.relative_to(root).parts:
        current = current / part
        if current.exists() and _is_link(current):
            raise ValueError(f"Maintenance directory cannot traverse a symlink or junction: {current}")
    directory.mkdir(parents=True, exist_ok=True)
    if _is_link(directory) or not directory.is_dir():
        raise ValueError(f"Unsafe maintenance directory: {directory}")


def _assert_safe_live_runtime(root: Path) -> None:
    """Reject linked/reparse SQLite paths before maintenance opens the ledger."""

    runtime = root / ".mythoframe"
    _ensure_safe_directory(root, runtime)
    for path in (
        runtime / "runtime.sqlite3",
        runtime / "runtime.sqlite3-wal",
        runtime / "runtime.sqlite3-shm",
        runtime / "runtime.sqlite3-journal",
    ):
        try:
            facts = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"Live runtime path cannot be inspected safely: {path}") from exc
        if (
            _is_link_or_reparse(path, facts)
            or not stat.S_ISREG(facts.st_mode)
            or int(getattr(facts, "st_nlink", 1)) > 1
        ):
            raise ValueError(
                "Live runtime database and SQLite sidecars must be single-link real local files: "
                f"{path}"
            )


def _assert_no_link_components(base: Path, target: Path) -> None:
    current = base
    if _is_link(current):
        raise ValueError("Backup directory cannot be a symlink or junction.")
    for part in target.relative_to(base).parts:
        current = current / part
        if _is_link(current):
            raise ValueError("Backup path cannot traverse a symlink or junction.")


def _is_link(path: Path) -> bool:
    try:
        facts = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        # Maintenance is fail-closed: an entry that cannot be inspected must
        # never be traversed or opened as a SQLite destination.
        return True
    return _is_link_or_reparse(path, facts)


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


def _path_key(path: Path) -> str:
    absolute = os.path.abspath(path)
    return os.path.normcase(absolute)
