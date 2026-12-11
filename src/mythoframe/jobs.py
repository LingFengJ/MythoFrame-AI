"""Rebuildable SQLite execution ledger for local and external work."""

from __future__ import annotations

import json
import hashlib
import hmac
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from mythoframe.provider_runtime import redact_log_text, redact_value


SCHEMA_VERSION = 5
LEDGER_EXPORT_VERSION = 1
JOB_STATES = (
    "queued",
    "awaiting_approval",
    "running",
    "waiting_external",
    "waiting_for_user",
    "collecting",
    "succeeded",
    "failed",
    "cancelled",
    "interrupted",
)
TERMINAL_STATES = ("succeeded", "failed", "cancelled")
LEASED_STATES = ("running", "collecting")

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "cancelled"},
    "awaiting_approval": {"queued", "cancelled"},
    "running": {
        "waiting_external",
        "waiting_for_user",
        "collecting",
        "succeeded",
        "failed",
        "cancelled",
        "interrupted",
    },
    "waiting_external": {"collecting", "succeeded", "failed", "cancelled", "interrupted"},
    "waiting_for_user": {"collecting", "succeeded", "failed", "cancelled", "interrupted"},
    "collecting": {"waiting_external", "succeeded", "failed", "cancelled", "interrupted"},
    "failed": {"queued", "waiting_external"},
    "cancelled": {"queued", "waiting_external"},
    "interrupted": {"queued", "waiting_external", "cancelled"},
    "succeeded": set(),
}


class InvalidJobTransition(ValueError):
    """Raised when a requested state change violates the job state machine."""


class JobLeaseError(RuntimeError):
    """Raised when a worker attempts to mutate a job leased by another worker."""


@dataclass(frozen=True)
class Job:
    id: str
    project_slug: str
    kind: str
    provider: str
    state: str
    input: dict[str, Any]
    output: dict[str, Any]
    error: str
    idempotency_key: str
    attempt_count: int
    requires_approval: bool
    estimated_cost: str
    estimated_cost_amount: float | None
    cost_currency: str
    actual_cost_amount: float | None
    approved_utc: str
    approval_expires_at: float | None
    approval_consumed_utc: str
    approval_batch_id: str
    remote_id: str
    stage: str
    shot_number: int | None
    input_hash: str
    model: str
    settings: dict[str, Any]
    max_concurrency: int
    candidate_limit: int
    submitted_utc: str
    submission_started_utc: str
    submission_uncertain: bool
    archived: bool
    source_job_id: str
    imported_utc: str
    lease_owner: str
    lease_expires_at: float | None
    created_utc: str
    updated_utc: str


@dataclass(frozen=True)
class JobEvent:
    id: int
    job_id: str
    event_type: str
    state: str
    payload: dict[str, Any]
    created_utc: str


@dataclass(frozen=True)
class JobAttempt:
    id: int
    job_id: str
    attempt_number: int
    phase: str
    state: str
    provider: str
    remote_id: str
    error: str
    actual_cost_amount: float | None
    metadata: dict[str, Any]
    started_utc: str
    completed_utc: str


@dataclass(frozen=True)
class ApprovalBatch:
    """Durable, immutable paid-work approval scope.

    The bearer token is deliberately absent. Only its hash is persisted by the
    store, while callers receive the plaintext token directly from the
    application service that created or refreshed the batch.
    """

    id: str
    project_slug: str
    provider: str
    model: str
    stage: str
    job_ids: tuple[str, ...]
    candidate_total: int
    currency: str
    total_ceiling_amount: float
    scope_hash: str
    approval_expires_at: float
    consumed_utc: str
    created_utc: str
    updated_utc: str


class JobStore:
    """Small transaction-oriented store; creative project truth stays in files."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root.resolve()
        self.runtime_dir = self.workspace_root / ".mythoframe"
        self.path = self.runtime_dir / "runtime.sqlite3"

    def migrate(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Runtime database schema {current} is newer than supported {SCHEMA_VERSION}."
                )
            if current < 1:
                connection.executescript(
                    """
                    CREATE TABLE jobs (
                        id TEXT PRIMARY KEY,
                        project_slug TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        state TEXT NOT NULL,
                        input_json TEXT NOT NULL,
                        output_json TEXT NOT NULL DEFAULT '{}',
                        error TEXT NOT NULL DEFAULT '',
                        idempotency_key TEXT NOT NULL UNIQUE,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        requires_approval INTEGER NOT NULL DEFAULT 0,
                        estimated_cost TEXT NOT NULL DEFAULT '',
                        approved_utc TEXT NOT NULL DEFAULT '',
                        remote_id TEXT NOT NULL DEFAULT '',
                        lease_owner TEXT NOT NULL DEFAULT '',
                        lease_expires_at REAL,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        CHECK (state IN (
                            'queued', 'awaiting_approval', 'running', 'waiting_external',
                            'waiting_for_user', 'collecting', 'succeeded', 'failed',
                            'cancelled', 'interrupted'
                        ))
                    );
                    CREATE INDEX jobs_state_created_idx ON jobs(state, created_utc);
                    CREATE INDEX jobs_project_updated_idx ON jobs(project_slug, updated_utc DESC);

                    CREATE TABLE job_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                        event_type TEXT NOT NULL,
                        state TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        created_utc TEXT NOT NULL
                    );
                    CREATE INDEX job_events_job_id_idx ON job_events(job_id, id);
                    """
                )
                connection.execute("PRAGMA user_version = 1")
                current = 1
            if current < 2:
                connection.executescript(
                    """
                    ALTER TABLE jobs ADD COLUMN stage TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN shot_number INTEGER;
                    ALTER TABLE jobs ADD COLUMN input_hash TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN model TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN settings_json TEXT NOT NULL DEFAULT '{}';
                    ALTER TABLE jobs ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1;
                    ALTER TABLE jobs ADD COLUMN candidate_limit INTEGER NOT NULL DEFAULT 1;
                    ALTER TABLE jobs ADD COLUMN estimated_cost_amount REAL;
                    ALTER TABLE jobs ADD COLUMN cost_currency TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN actual_cost_amount REAL;
                    ALTER TABLE jobs ADD COLUMN approval_token_hash TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN approval_expires_at REAL;
                    ALTER TABLE jobs ADD COLUMN approval_consumed_utc TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN submitted_utc TEXT NOT NULL DEFAULT '';

                    CREATE TABLE job_attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                        attempt_number INTEGER NOT NULL,
                        phase TEXT NOT NULL,
                        state TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        remote_id TEXT NOT NULL DEFAULT '',
                        error TEXT NOT NULL DEFAULT '',
                        actual_cost_amount REAL,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        started_utc TEXT NOT NULL,
                        completed_utc TEXT NOT NULL DEFAULT '',
                        UNIQUE(job_id, attempt_number)
                    );
                    CREATE INDEX job_attempts_job_idx ON job_attempts(job_id, id);
                    CREATE INDEX jobs_provider_state_idx ON jobs(provider, state, created_utc);
                    """
                )
                connection.execute("PRAGMA user_version = 2")
                current = 2
            if current < 3:
                connection.executescript(
                    """
                    ALTER TABLE jobs ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0;
                    ALTER TABLE jobs ADD COLUMN source_job_id TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN imported_utc TEXT NOT NULL DEFAULT '';
                    CREATE INDEX jobs_project_archived_idx
                        ON jobs(project_slug, is_archived, created_utc DESC);
                    """
                )
                connection.execute("PRAGMA user_version = 3")
                current = 3
            if current < 4:
                connection.executescript(
                    """
                    ALTER TABLE jobs ADD COLUMN submission_started_utc TEXT NOT NULL DEFAULT '';
                    ALTER TABLE jobs ADD COLUMN submission_uncertain INTEGER NOT NULL DEFAULT 0;
                    CREATE INDEX jobs_submission_uncertain_idx
                        ON jobs(submission_uncertain, state, updated_utc);
                    """
                )
                connection.execute("PRAGMA user_version = 4")
                current = 4
            if current < 5:
                connection.executescript(
                    """
                    ALTER TABLE jobs ADD COLUMN approval_batch_id TEXT NOT NULL DEFAULT '';
                    CREATE INDEX jobs_approval_batch_idx
                        ON jobs(approval_batch_id, state, updated_utc);

                    CREATE TABLE approval_batches (
                        id TEXT PRIMARY KEY,
                        project_slug TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        job_ids_json TEXT NOT NULL,
                        candidate_total INTEGER NOT NULL,
                        currency TEXT NOT NULL,
                        total_ceiling_amount REAL NOT NULL,
                        scope_hash TEXT NOT NULL,
                        approval_token_hash TEXT NOT NULL,
                        approval_expires_at REAL NOT NULL,
                        consumed_utc TEXT NOT NULL DEFAULT '',
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        CHECK (candidate_total > 0),
                        CHECK (total_ceiling_amount >= 0)
                    );
                    CREATE INDEX approval_batches_project_created_idx
                        ON approval_batches(project_slug, created_utc DESC);
                    """
                )
                connection.execute("PRAGMA user_version = 5")

    def schema_version(self) -> int:
        self.migrate()
        with self._connect() as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def create_job(
        self,
        *,
        project_slug: str,
        kind: str,
        provider: str,
        input: dict[str, Any],
        idempotency_key: str,
        requires_approval: bool = False,
        estimated_cost: str = "",
        estimated_cost_amount: float | None = None,
        cost_currency: str = "",
        approval_token: str = "",
        approval_ttl_seconds: float = 900.0,
        stage: str = "",
        shot_number: int | None = None,
        input_hash: str = "",
        model: str = "",
        settings: dict[str, Any] | None = None,
        max_concurrency: int = 1,
        candidate_limit: int = 1,
    ) -> Job:
        self.migrate()
        now = _utc_stamp()
        job_id = uuid.uuid4().hex
        state = "awaiting_approval" if requires_approval else "queued"
        normalized_hash = input_hash or hashlib.sha256(_json(input).encode("utf-8")).hexdigest()
        normalized_concurrency = max(1, min(int(max_concurrency), 32))
        normalized_candidates = max(1, min(int(candidate_limit), 20))
        if estimated_cost_amount is not None and estimated_cost_amount < 0:
            raise ValueError("estimated_cost_amount cannot be negative.")
        approval_hash = _hash_approval_token(approval_token) if approval_token else ""
        approval_expires_at = (
            time.time() + max(1.0, approval_ttl_seconds)
            if requires_approval and approval_token
            else None
        )
        with self._connect() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO jobs (
                        id, project_slug, kind, provider, state, input_json,
                        idempotency_key, requires_approval, estimated_cost,
                        estimated_cost_amount, cost_currency, approval_token_hash,
                        approval_expires_at, stage, shot_number, input_hash, model,
                        settings_json, max_concurrency, candidate_limit,
                        created_utc, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        project_slug,
                        kind,
                        provider,
                        state,
                        _json(input),
                        idempotency_key,
                        int(requires_approval),
                        estimated_cost,
                        estimated_cost_amount,
                        cost_currency.strip().upper(),
                        approval_hash,
                        approval_expires_at,
                        stage,
                        shot_number,
                        normalized_hash,
                        model,
                        _json(settings or {}),
                        normalized_concurrency,
                        normalized_candidates,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                existing = connection.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is None:
                    raise
                return _job(existing)
            self._append_event(
                connection,
                job_id,
                "created",
                state,
                {"provider": provider, "kind": kind},
                now,
            )
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Job:
        self.migrate()
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown job: {job_id}")
        return _job(row)

    def list_jobs(
        self,
        *,
        project_slug: str | None = None,
        states: Iterable[str] | None = None,
        limit: int = 100,
        before: tuple[str, str] | None = None,
    ) -> list[Job]:
        self.migrate()
        where: list[str] = []
        parameters: list[object] = []
        if project_slug:
            where.append("project_slug = ?")
            parameters.append(project_slug)
        state_values = tuple(states or ())
        if state_values:
            invalid = set(state_values) - set(JOB_STATES)
            if invalid:
                raise ValueError(f"Unknown job state(s): {', '.join(sorted(invalid))}")
            placeholders = ", ".join("?" for _ in state_values)
            where.append(f"state IN ({placeholders})")
            parameters.extend(state_values)
        if before is not None:
            before_created_utc, before_id = before
            if not before_created_utc or not before_id:
                raise ValueError("Job cursor requires created_utc and id.")
            where.append("(created_utc < ? OR (created_utc = ? AND id < ?))")
            parameters.extend((before_created_utc, before_created_utc, before_id))
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        parameters.append(max(1, min(limit, 1000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM jobs {clause} ORDER BY created_utc DESC, id DESC LIMIT ?",
                parameters,
            ).fetchall()
        return [_job(row) for row in rows]

    def count_jobs_by_state(
        self,
        *,
        project_slug: str | None = None,
        states: Iterable[str] | None = None,
    ) -> tuple[int, dict[str, int]]:
        self.migrate()
        where: list[str] = []
        parameters: list[object] = []
        if project_slug:
            where.append("project_slug = ?")
            parameters.append(project_slug)
        state_values = tuple(states or ())
        if state_values:
            invalid = set(state_values) - set(JOB_STATES)
            if invalid:
                raise ValueError(f"Unknown job state(s): {', '.join(sorted(invalid))}")
            placeholders = ", ".join("?" for _ in state_values)
            where.append(f"state IN ({placeholders})")
            parameters.extend(state_values)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT state, COUNT(*) AS count FROM jobs {clause} GROUP BY state",
                parameters,
            ).fetchall()
        counts = {str(row["state"]): int(row["count"]) for row in rows}
        return sum(counts.values()), counts

    def create_paid_job_batch(
        self,
        *,
        project_slug: str,
        provider: str,
        model: str,
        stage: str,
        currency: str,
        job_specs: list[dict[str, Any]],
        approval_token: str,
        ttl_seconds: float = 900.0,
    ) -> tuple[ApprovalBatch | None, list[Job]]:
        """Create/deduplicate paid jobs and bind their approval scope atomically.

        The write lock spans idempotency lookup, every new job insert, and batch
        binding. If an existing awaiting job overlaps another immutable batch,
        all new inserts from this call roll back with the conflict.
        """

        identity = {
            "project_slug": _required_batch_identity(project_slug, "project_slug"),
            "provider": _required_batch_identity(provider, "provider"),
            "model": _required_batch_identity(model, "model"),
            "stage": _required_batch_identity(stage, "stage"),
        }
        normalized_currency = str(currency or "").strip().upper()
        if not normalized_currency or len(normalized_currency) > 12:
            raise ValueError("paid batch currency must be between 1 and 12 characters.")
        if not isinstance(job_specs, list) or not job_specs:
            raise ValueError("paid batch job_specs must be a non-empty list.")
        if len(job_specs) > 100:
            raise ValueError("paid batch cannot contain more than 100 jobs.")
        token_hash = _required_approval_token_hash(approval_token)
        ttl = _approval_ttl(ttl_seconds)

        prepared: list[dict[str, Any]] = []
        idempotency_keys: list[str] = []
        for raw in job_specs:
            if not isinstance(raw, dict):
                raise ValueError("every paid batch job specification must be an object.")
            payload = raw.get("input")
            if not isinstance(payload, dict):
                raise ValueError("paid batch job input must be an object.")
            kind = str(raw.get("kind") or "").strip()
            idempotency_key = str(raw.get("idempotency_key") or "").strip()
            if not kind or not idempotency_key:
                raise ValueError("paid batch jobs require kind and idempotency_key.")
            raw_amount = raw.get("estimated_cost_amount")
            if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float)):
                raise ValueError("paid batch jobs require a numeric estimated cost.")
            amount = float(raw_amount)
            if not math.isfinite(amount) or amount <= 0:
                raise ValueError("paid batch job estimates must be finite and positive.")
            settings = raw.get("settings", {})
            if not isinstance(settings, dict):
                raise ValueError("paid batch job settings must be an object.")
            shot_number = raw.get("shot_number")
            if shot_number is not None and (
                isinstance(shot_number, bool) or not isinstance(shot_number, int)
            ):
                raise ValueError("paid batch shot_number must be an integer or null.")
            normalized_hash = str(raw.get("input_hash") or "").strip() or hashlib.sha256(
                _json(payload).encode("utf-8")
            ).hexdigest()
            prepared.append(
                {
                    "id": uuid.uuid4().hex,
                    "kind": kind,
                    "input": payload,
                    "input_json": _json(payload),
                    "idempotency_key": idempotency_key,
                    "estimated_cost": str(raw.get("estimated_cost") or ""),
                    "estimated_cost_amount": amount,
                    "shot_number": shot_number,
                    "input_hash": normalized_hash,
                    "settings_json": _json(settings),
                    "max_concurrency": max(
                        1, min(int(raw.get("max_concurrency") or 1), 32)
                    ),
                    "candidate_limit": max(
                        1, min(int(raw.get("candidate_limit") or 1), 20)
                    ),
                }
            )
            idempotency_keys.append(idempotency_key)
        if len(set(idempotency_keys)) != len(idempotency_keys):
            raise ValueError("paid batch idempotency keys must be unique.")

        self.migrate()
        now = _utc_stamp()
        expires_at = time.time() + ttl
        key_placeholders = ", ".join("?" for _ in idempotency_keys)
        requested_ids: list[str] = []
        batch_id = ""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_rows = connection.execute(
                f"SELECT * FROM jobs WHERE idempotency_key IN ({key_placeholders})",
                idempotency_keys,
            ).fetchall()
            existing_by_key = {
                str(row["idempotency_key"]): row for row in existing_rows
            }
            for spec in prepared:
                existing = existing_by_key.get(spec["idempotency_key"])
                if existing is not None:
                    if (
                        str(existing["project_slug"]) != identity["project_slug"]
                        or str(existing["provider"]) != identity["provider"]
                        or str(existing["model"]) != identity["model"]
                        or str(existing["stage"]) != identity["stage"]
                        or str(existing["kind"]) != spec["kind"]
                        or str(existing["input_hash"]) != spec["input_hash"]
                        or not bool(existing["requires_approval"])
                        or str(existing["cost_currency"]).upper() != normalized_currency
                        or existing["estimated_cost_amount"] is None
                        or round(float(existing["estimated_cost_amount"]), 6)
                        != round(spec["estimated_cost_amount"], 6)
                    ):
                        raise InvalidJobTransition(
                            "Paid batch idempotency collision does not match the requested immutable job."
                        )
                    requested_ids.append(str(existing["id"]))
                    continue

                connection.execute(
                    """
                    INSERT INTO jobs (
                        id, project_slug, kind, provider, state, input_json,
                        idempotency_key, requires_approval, estimated_cost,
                        estimated_cost_amount, cost_currency, approval_token_hash,
                        approval_expires_at, stage, shot_number, input_hash, model,
                        settings_json, max_concurrency, candidate_limit,
                        created_utc, updated_utc
                    ) VALUES (?, ?, ?, ?, 'awaiting_approval', ?, ?, 1, ?, ?, ?, '',
                              NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        spec["id"],
                        identity["project_slug"],
                        spec["kind"],
                        identity["provider"],
                        spec["input_json"],
                        spec["idempotency_key"],
                        spec["estimated_cost"],
                        spec["estimated_cost_amount"],
                        normalized_currency,
                        identity["stage"],
                        spec["shot_number"],
                        spec["input_hash"],
                        identity["model"],
                        spec["settings_json"],
                        spec["max_concurrency"],
                        spec["candidate_limit"],
                        now,
                        now,
                    ),
                )
                self._append_event(
                    connection,
                    spec["id"],
                    "created",
                    "awaiting_approval",
                    {"provider": identity["provider"], "kind": spec["kind"]},
                    now,
                )
                requested_ids.append(spec["id"])

            id_placeholders = ", ".join("?" for _ in requested_ids)
            rows = connection.execute(
                f"SELECT * FROM jobs WHERE id IN ({id_placeholders})",
                requested_ids,
            ).fetchall()
            approvable = [
                row for row in rows if str(row["state"]) == "awaiting_approval"
            ]
            if approvable:
                scope = _normalize_approval_scope(
                    {
                        **identity,
                        "job_ids": [str(row["id"]) for row in approvable],
                        "candidate_total": sum(
                            _paid_candidate_count(row) for row in approvable
                        ),
                        "currency": normalized_currency,
                        "total_ceiling_amount": round(
                            math.fsum(
                                float(row["estimated_cost_amount"])
                                for row in approvable
                            ),
                            6,
                        ),
                    }
                )
                batch_id = self._create_approval_batch_in_transaction(
                    connection,
                    scope,
                    token_hash=token_hash,
                    expires_at=expires_at,
                    now=now,
                )
            connection.commit()

        batch = self.get_approval_batch(batch_id) if batch_id else None
        return batch, [self.get_job(job_id) for job_id in requested_ids]

    def create_approval_batch(
        self,
        *,
        scope: dict[str, Any],
        approval_token: str,
        ttl_seconds: float = 900.0,
    ) -> ApprovalBatch:
        """Create or safely rotate the token for one immutable approval scope.

        Repeating the exact same still-pending scope keeps its durable batch id
        but requires a different token. Any partial or overlapping scope is
        rejected before the ledger is changed.
        """

        normalized = _normalize_approval_scope(scope)
        token_hash = _required_approval_token_hash(approval_token)
        ttl = _approval_ttl(ttl_seconds)
        now = _utc_stamp()
        expires_at = time.time() + ttl

        self.migrate()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch_id = self._create_approval_batch_in_transaction(
                connection,
                normalized,
                token_hash=token_hash,
                expires_at=expires_at,
                now=now,
            )
            connection.commit()
        return self.get_approval_batch(batch_id)

    def _create_approval_batch_in_transaction(
        self,
        connection: sqlite3.Connection,
        normalized: dict[str, Any],
        *,
        token_hash: str,
        expires_at: float,
        now: str,
    ) -> str:
        """Bind an exact scope using the caller's already-open write transaction."""

        scope_hash = _approval_scope_hash(normalized)
        job_ids = tuple(normalized["job_ids"])
        placeholders = ", ".join("?" for _ in job_ids)
        rows = connection.execute(
            f"SELECT * FROM jobs WHERE id IN ({placeholders})",
            job_ids,
        ).fetchall()
        missing = sorted(set(job_ids) - {str(row["id"]) for row in rows})
        if missing:
            raise KeyError(f"Unknown approval batch job(s): {', '.join(missing)}")
        _validate_approval_job_rows(rows, normalized)

        assigned = {str(row["approval_batch_id"] or "") for row in rows}
        assigned.discard("")
        event_type = "approval_batch_created"
        if assigned:
            if len(assigned) != 1 or any(not row["approval_batch_id"] for row in rows):
                raise InvalidJobTransition(
                    "Approval jobs overlap another batch; use the exact original batch scope."
                )
            batch_id = assigned.pop()
            batch_row = connection.execute(
                "SELECT * FROM approval_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch_row is None:
                raise InvalidJobTransition(
                    "Approval jobs reference a missing batch; create fresh jobs for review."
                )
            if _approval_scope_from_row(batch_row) != normalized:
                raise InvalidJobTransition(
                    "Approval jobs overlap another batch; use the exact original batch scope."
                )
            if str(batch_row["consumed_utc"] or ""):
                raise InvalidJobTransition("Approval batch has already been consumed.")
            if hmac.compare_digest(str(batch_row["approval_token_hash"]), token_hash):
                raise ValueError(
                    "A refreshed approval batch requires a fresh approval token."
                )
            updated = connection.execute(
                """
                UPDATE approval_batches
                SET approval_token_hash = ?, approval_expires_at = ?, updated_utc = ?
                WHERE id = ? AND consumed_utc = ''
                """,
                (token_hash, expires_at, now, batch_id),
            )
            if updated.rowcount != 1:
                raise InvalidJobTransition("Approval batch is no longer pending.")
            event_type = "approval_batch_refreshed"
        else:
            batch_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO approval_batches (
                    id, project_slug, provider, model, stage, job_ids_json,
                    candidate_total, currency, total_ceiling_amount, scope_hash,
                    approval_token_hash, approval_expires_at, created_utc, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    normalized["project_slug"],
                    normalized["provider"],
                    normalized["model"],
                    normalized["stage"],
                    json.dumps(job_ids, ensure_ascii=False, separators=(",", ":")),
                    normalized["candidate_total"],
                    normalized["currency"],
                    normalized["total_ceiling_amount"],
                    scope_hash,
                    token_hash,
                    expires_at,
                    now,
                    now,
                ),
            )
            updated = connection.execute(
                f"""
                UPDATE jobs
                SET approval_batch_id = ?, approval_token_hash = '',
                    approval_expires_at = NULL, updated_utc = ?
                WHERE id IN ({placeholders})
                  AND approval_batch_id = ''
                  AND state = 'awaiting_approval'
                """,
                (batch_id, now, *job_ids),
            )
            if updated.rowcount != len(job_ids):
                raise InvalidJobTransition(
                    "Approval jobs changed while the batch was being created."
                )

        for job_id in job_ids:
            self._append_event(
                connection,
                job_id,
                event_type,
                "awaiting_approval",
                {"approval_batch_id": batch_id, "scope_hash": scope_hash},
                now,
            )
        return batch_id

    def get_approval_batch(self, batch_id: str) -> ApprovalBatch:
        self.migrate()
        normalized_id = str(batch_id or "").strip()
        if not normalized_id:
            raise ValueError("approval_batch_id is required.")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM approval_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown approval batch: {normalized_id}")
        return _approval_batch(row)

    def approve_batch(
        self,
        batch_id: str,
        *,
        project_slug: str,
        approval_token: str,
        scope: dict[str, Any],
    ) -> tuple[ApprovalBatch, list[Job]]:
        """Approve every job in an exact paid batch, or mutate nothing."""

        normalized_id = str(batch_id or "").strip()
        if not normalized_id:
            raise ValueError("approval_batch_id is required.")
        normalized_scope = _normalize_approval_scope(scope)
        normalized_project = str(project_slug or "").strip()
        if normalized_scope["project_slug"] != normalized_project:
            raise PermissionError("Approval scope does not match the requested project.")
        token_hash = _required_approval_token_hash(approval_token)
        job_ids = tuple(normalized_scope["job_ids"])
        placeholders = ", ".join("?" for _ in job_ids)
        now = _utc_stamp()

        self.migrate()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch_row = connection.execute(
                "SELECT * FROM approval_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
            if batch_row is None:
                raise KeyError(f"Unknown approval batch: {normalized_id}")
            stored_scope = _approval_scope_from_row(batch_row)
            if stored_scope != normalized_scope:
                raise PermissionError(
                    "Submitted approval scope does not match the immutable batch scope."
                )
            if str(batch_row["project_slug"]) != normalized_project:
                raise PermissionError("Approval batch belongs to another project.")
            if str(batch_row["consumed_utc"] or ""):
                raise InvalidJobTransition("Approval batch has already been consumed.")
            if float(batch_row["approval_expires_at"]) <= 0:
                raise InvalidJobTransition("Approval batch has been cancelled.")
            if not hmac.compare_digest(
                str(batch_row["approval_token_hash"]), token_hash
            ):
                raise PermissionError("Invalid approval batch token.")
            if float(batch_row["approval_expires_at"]) < time.time():
                raise PermissionError(
                    "Approval batch token expired; create a fresh batch approval."
                )

            rows = connection.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders})",
                job_ids,
            ).fetchall()
            if {str(row["id"]) for row in rows} != set(job_ids):
                raise InvalidJobTransition(
                    "Approval batch is missing one or more durable jobs."
                )
            _validate_approval_job_rows(
                rows,
                normalized_scope,
                approval_batch_id=normalized_id,
            )

            updated = connection.execute(
                f"""
                UPDATE jobs
                SET state = 'queued', approved_utc = ?, approval_consumed_utc = ?,
                    approval_token_hash = '', approval_expires_at = NULL,
                    lease_owner = '', lease_expires_at = NULL, updated_utc = ?
                WHERE id IN ({placeholders})
                  AND approval_batch_id = ?
                  AND state = 'awaiting_approval'
                """,
                (now, now, now, *job_ids, normalized_id),
            )
            if updated.rowcount != len(job_ids):
                raise InvalidJobTransition(
                    "Approval batch changed during approval; no jobs were approved."
                )
            consumed = connection.execute(
                """
                UPDATE approval_batches
                SET consumed_utc = ?, updated_utc = ?
                WHERE id = ? AND consumed_utc = ''
                """,
                (now, now, normalized_id),
            )
            if consumed.rowcount != 1:
                raise InvalidJobTransition(
                    "Approval batch was consumed concurrently; no jobs were approved."
                )
            for job_id in job_ids:
                self._append_event(
                    connection,
                    job_id,
                    "approved",
                    "queued",
                    {
                        "approval_batch_id": normalized_id,
                        "scope_hash": str(batch_row["scope_hash"]),
                    },
                    now,
                )
            connection.commit()

        return (
            self.get_approval_batch(normalized_id),
            [self.get_job(job_id) for job_id in job_ids],
        )

    def cancel_approval_batch(
        self,
        batch_id: str,
        *,
        project_slug: str,
    ) -> tuple[ApprovalBatch, list[Job]]:
        """Cancel every unconsumed member of one exact paid batch atomically.

        Cancellation clears the batch credential and marks its expiry as zero,
        leaving the immutable scope and per-job audit history durable while
        making the authorization permanently unusable. A formerly partial
        per-job cancellation from an older runtime is repaired only when every
        member is still either awaiting approval or already cancelled and no
        member has any approval or provider-submission evidence.
        """

        normalized_id = str(batch_id or "").strip()
        normalized_project = str(project_slug or "").strip()
        if not normalized_id:
            raise ValueError("approval_batch_id is required.")
        if not normalized_project:
            raise ValueError("project_slug is required.")

        self.migrate()
        now = _utc_stamp()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            batch_row = connection.execute(
                "SELECT * FROM approval_batches WHERE id = ?", (normalized_id,)
            ).fetchone()
            if batch_row is None:
                raise KeyError(f"Unknown approval batch: {normalized_id}")
            if str(batch_row["project_slug"]) != normalized_project:
                raise PermissionError("Approval batch belongs to another project.")
            if str(batch_row["consumed_utc"] or ""):
                raise InvalidJobTransition(
                    "An approved batch cannot be cancelled through the pending-approval workflow."
                )

            scope = _approval_scope_from_row(batch_row)
            job_ids = tuple(scope["job_ids"])
            placeholders = ", ".join("?" for _ in job_ids)
            rows = connection.execute(
                f"SELECT * FROM jobs WHERE id IN ({placeholders})",
                job_ids,
            ).fetchall()
            _validate_approval_job_rows(
                rows,
                scope,
                approval_batch_id=normalized_id,
                allowed_states=frozenset({"awaiting_approval", "cancelled"}),
            )
            for row in rows:
                if (
                    str(row["approved_utc"] or "")
                    or str(row["approval_consumed_utc"] or "")
                ):
                    raise InvalidJobTransition(
                        f"Approval job {row['id']} already contains consumed approval evidence."
                    )

            already_cancelled = (
                float(batch_row["approval_expires_at"]) <= 0
                and not str(batch_row["approval_token_hash"] or "")
            )
            if already_cancelled:
                if any(str(row["state"]) != "cancelled" for row in rows):
                    raise InvalidJobTransition(
                        "Cancelled approval batch has non-cancelled members; inspect the ledger."
                    )
                connection.commit()
                return (
                    self.get_approval_batch(normalized_id),
                    [self.get_job(job_id) for job_id in job_ids],
                )

            updated = connection.execute(
                f"""
                UPDATE jobs
                SET state = 'cancelled', lease_owner = '', lease_expires_at = NULL,
                    updated_utc = ?
                WHERE id IN ({placeholders})
                  AND approval_batch_id = ?
                  AND state IN ('awaiting_approval', 'cancelled')
                """,
                (now, *job_ids, normalized_id),
            )
            if updated.rowcount != len(job_ids):
                raise InvalidJobTransition(
                    "Approval batch changed during cancellation; no jobs were cancelled."
                )
            closed = connection.execute(
                """
                UPDATE approval_batches
                SET approval_token_hash = '', approval_expires_at = 0, updated_utc = ?
                WHERE id = ? AND consumed_utc = ''
                """,
                (now, normalized_id),
            )
            if closed.rowcount != 1:
                raise InvalidJobTransition(
                    "Approval batch changed during cancellation; no jobs were cancelled."
                )
            for job_id in job_ids:
                self._append_event(
                    connection,
                    job_id,
                    "approval_batch_cancelled",
                    "cancelled",
                    {
                        "approval_batch_id": normalized_id,
                        "scope_hash": str(batch_row["scope_hash"]),
                        "fresh_retry_required": True,
                    },
                    now,
                )
            connection.commit()

        return (
            self.get_approval_batch(normalized_id),
            [self.get_job(job_id) for job_id in job_ids],
        )

    def approve_job(self, job_id: str, approval_token: str = "") -> Job:
        job = self.get_job(job_id)
        self._require_runnable(job)
        if job.approval_batch_id:
            batch = self.get_approval_batch(job.approval_batch_id)
            if len(batch.job_ids) != 1 or batch.job_ids[0] != job.id:
                raise InvalidJobTransition(
                    "This job belongs to a paid approval batch and must be approved atomically."
                )
            _, approved = self.approve_batch(
                batch.id,
                project_slug=batch.project_slug,
                approval_token=approval_token,
                scope=approval_batch_scope(batch),
            )
            return approved[0]
        with self._connect() as connection:
            row = connection.execute(
                "SELECT approval_token_hash, approval_expires_at FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown job: {job_id}")
        expected_hash = str(row["approval_token_hash"] or "")
        if job.requires_approval and job.state == "awaiting_approval" and not expected_hash:
            raise PermissionError(
                "Paid job has no valid legacy approval token; create a fresh exact approval batch."
            )
        if expected_hash:
            if not approval_token or not hmac.compare_digest(
                expected_hash,
                _hash_approval_token(approval_token),
            ):
                raise PermissionError("Invalid approval token.")
            expires = row["approval_expires_at"]
            if expires is not None and float(expires) < time.time():
                raise PermissionError("Approval token expired; create a fresh batch approval.")
        if job.state != "awaiting_approval":
            raise InvalidJobTransition(
                f"Cannot approve job {job_id} from {job.state}."
            )
        now = _utc_stamp()
        return self._transition(
            job_id,
            "queued",
            event_type="approved",
            fields={"approved_utc": now, "approval_consumed_utc": now},
            paid_approval=True,
        )

    def refresh_approval_token(
        self,
        job_id: str,
        approval_token: str,
        *,
        ttl_seconds: float = 900.0,
    ) -> Job:
        if not approval_token:
            raise ValueError("approval_token is required.")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT state, is_archived, approval_batch_id FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot be approved. Create a fresh job."
                )
            if str(row["approval_batch_id"] or ""):
                raise InvalidJobTransition(
                    "Paid approval batch tokens can only be refreshed through exact batch creation."
                )
            if row["state"] != "awaiting_approval":
                return self.get_job(job_id)
            connection.execute(
                """
                UPDATE jobs SET approval_token_hash = ?, approval_expires_at = ?, updated_utc = ?
                WHERE id = ? AND state = 'awaiting_approval'
                """,
                (
                    _hash_approval_token(approval_token),
                    time.time() + max(1.0, ttl_seconds),
                    _utc_stamp(),
                    job_id,
                ),
            )
        return self.get_job(job_id)

    def lease_next(
        self,
        worker_id: str,
        *,
        lease_seconds: float = 30.0,
        project_slug: str | None = None,
    ) -> Job | None:
        self.migrate()
        now_epoch = time.time()
        now = _utc_stamp()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            project_scope = " AND candidate.project_slug = ?" if project_slug else ""
            parameters: tuple[object, ...] = (project_slug,) if project_slug else ()
            row = connection.execute(
                f"""
                SELECT candidate.* FROM jobs AS candidate
                WHERE candidate.state = 'queued'
                  AND candidate.is_archived = 0
                  {project_scope}
                  AND (
                    candidate.kind != 'local:assemble_preview'
                    OR NOT EXISTS (
                      SELECT 1
                      FROM json_each(candidate.input_json, '$.media_job_ids') AS dependency
                      LEFT JOIN jobs AS prerequisite ON prerequisite.id = dependency.value
                      WHERE prerequisite.id IS NULL OR prerequisite.state != 'succeeded'
                    )
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM json_each(candidate.input_json, '$.depends_on_job_ids') AS dependency
                    LEFT JOIN jobs AS prerequisite ON prerequisite.id = dependency.value
                    WHERE prerequisite.id IS NULL OR prerequisite.state != 'succeeded'
                  )
                  AND (
                    SELECT COUNT(*) FROM jobs AS active
                    WHERE active.provider = candidate.provider
                      AND active.state IN ('running', 'waiting_external', 'collecting')
                  ) < candidate.max_concurrency
                  AND (
                    candidate.provider NOT IN ('local_bonsai', 'local_ollama', 'local_minimax_h3')
                    OR NOT EXISTS (
                      SELECT 1 FROM jobs AS gpu
                      WHERE gpu.provider IN ('local_bonsai', 'local_ollama', 'local_minimax_h3')
                        AND gpu.provider != candidate.provider
                        AND gpu.state IN ('running', 'waiting_external', 'collecting')
                    )
                  )
                ORDER BY candidate.created_utc, candidate.id
                LIMIT 1
                """,
                parameters,
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            connection.execute(
                """
                UPDATE jobs
                SET state = 'running', attempt_count = attempt_count + 1,
                    lease_owner = ?, lease_expires_at = ?, updated_utc = ?
                WHERE id = ? AND state = 'queued'
                """,
                (worker_id, now_epoch + max(lease_seconds, 0.0), now, row["id"]),
            )
            self._append_event(
                connection,
                row["id"],
                "leased",
                "running",
                {"worker_id": worker_id},
                now,
            )
            self._start_attempt(
                connection,
                row,
                attempt_number=int(row["attempt_count"]) + 1,
                phase="execute",
                now=now,
            )
            connection.commit()
        return self.get_job(str(row["id"]))

    def lease_next_external(
        self,
        worker_id: str,
        *,
        lease_seconds: float = 30.0,
        project_slug: str | None = None,
    ) -> Job | None:
        """Lease one submitted external job for a replay-safe poll/collect pass."""

        self.migrate()
        now_epoch = time.time()
        now = _utc_stamp()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            project_scope = " AND project_slug = ?" if project_slug else ""
            parameters: tuple[object, ...] = (project_slug,) if project_slug else ()
            row = connection.execute(
                f"""
                SELECT * FROM jobs
                WHERE state = 'waiting_external' AND remote_id != ''
                  AND is_archived = 0
                  {project_scope}
                ORDER BY updated_utc, id
                LIMIT 1
                """,
                parameters,
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            attempt_number = int(row["attempt_count"]) + 1
            connection.execute(
                """
                UPDATE jobs
                SET state = 'collecting', attempt_count = ?, lease_owner = ?,
                    lease_expires_at = ?, updated_utc = ?
                WHERE id = ? AND state = 'waiting_external'
                """,
                (
                    attempt_number,
                    worker_id,
                    now_epoch + max(lease_seconds, 0.0),
                    now,
                    row["id"],
                ),
            )
            self._append_event(
                connection,
                str(row["id"]),
                "external_poll_leased",
                "collecting",
                {"worker_id": worker_id, "remote_id": str(row["remote_id"])},
                now,
            )
            self._start_attempt(
                connection,
                row,
                attempt_number=attempt_number,
                phase="poll_collect",
                now=now,
            )
            connection.commit()
        return self.get_job(str(row["id"]))

    def heartbeat(self, job_id: str, worker_id: str, *, lease_seconds: float = 30.0) -> Job:
        self.migrate()
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown job: {job_id}")
            self._require_lease(row, worker_id)
            if row["state"] not in LEASED_STATES:
                raise JobLeaseError(f"Job {job_id} is not in a leased state.")
            connection.execute(
                "UPDATE jobs SET lease_expires_at = ?, updated_utc = ? WHERE id = ?",
                (time.time() + max(lease_seconds, 0.0), _utc_stamp(), job_id),
            )
        return self.get_job(job_id)

    def require_provider_submission_authorized(
        self,
        job_id: str,
        worker_id: str,
        *,
        provider_paid: bool = False,
    ) -> Job:
        """Verify the leased job's paid approval before any provider-side call."""

        self.migrate()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot contact a provider."
                )
            self._require_lease(row, worker_id)
            if row["state"] != "running":
                raise InvalidJobTransition(
                    f"Cannot authorize provider submission for job {job_id} from {row['state']}."
                )
            self._require_consumed_paid_approval(
                connection,
                row,
                provider_paid=provider_paid,
            )
        return self.get_job(job_id)

    def mark_submission_started(
        self,
        job_id: str,
        worker_id: str,
        *,
        idempotent_submit: bool,
        supports_reconciliation: bool,
        provider_paid: bool = False,
    ) -> Job:
        """Persist the provider capability boundary before external submit I/O."""

        self.migrate()
        now = _utc_stamp()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                connection.rollback()
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot contact a provider."
                )
            self._require_lease(row, worker_id)
            if row["state"] != "running":
                connection.rollback()
                raise InvalidJobTransition(
                    f"Cannot start provider submission for job {job_id} from {row['state']}."
                )
            if str(row["remote_id"] or ""):
                connection.rollback()
                raise InvalidJobTransition(
                    f"Job {job_id} already has a confirmed remote submission."
                )
            self._require_consumed_paid_approval(
                connection,
                row,
                provider_paid=provider_paid,
            )
            settings = _load_json(row["settings_json"])
            settings["idempotent_submit"] = bool(idempotent_submit)
            settings["supports_submission_reconciliation"] = bool(supports_reconciliation)
            started = str(row["submission_started_utc"] or "") or now
            connection.execute(
                """
                UPDATE jobs
                SET submission_started_utc = ?, settings_json = ?, updated_utc = ?
                WHERE id = ?
                """,
                (started, _json(settings), now, job_id),
            )
            self._append_event(
                connection,
                job_id,
                "submission_started",
                "running",
                {
                    "idempotent_submit": bool(idempotent_submit),
                    "supports_reconciliation": bool(supports_reconciliation),
                },
                now,
            )
            connection.commit()
        return self.get_job(job_id)

    def mark_submission_uncertain(self, job_id: str, *, reason_code: str) -> Job:
        """Record that a provider may have accepted work without returning an id."""

        self.migrate()
        now = _utc_stamp()
        safe_reason = _safe_reason_code(reason_code)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                connection.rollback()
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot change submission state."
                )
            if not str(row["submission_started_utc"] or "") or str(row["remote_id"] or ""):
                connection.commit()
                return self.get_job(job_id)
            if not bool(row["submission_uncertain"]):
                connection.execute(
                    "UPDATE jobs SET submission_uncertain = 1, updated_utc = ? WHERE id = ?",
                    (now, job_id),
                )
                self._append_event(
                    connection,
                    job_id,
                    "submission_uncertain",
                    str(row["state"]),
                    {"reason": safe_reason},
                    now,
                )
            connection.commit()
        return self.get_job(job_id)

    def transition(
        self,
        job_id: str,
        state: str,
        *,
        worker_id: str | None = None,
        event_type: str = "state_changed",
        payload: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        error: str = "",
        remote_id: str | None = None,
        actual_cost_amount: float | None = None,
        attempt_metadata: dict[str, Any] | None = None,
    ) -> Job:
        fields: dict[str, object] = {"error": error}
        if output is not None:
            fields["output_json"] = _json(output)
        if remote_id is not None:
            fields["remote_id"] = remote_id
            if remote_id:
                fields["submitted_utc"] = _utc_stamp()
                fields["submission_uncertain"] = 0
        if actual_cost_amount is not None:
            if actual_cost_amount < 0:
                raise ValueError("actual_cost_amount cannot be negative.")
            fields["actual_cost_amount"] = actual_cost_amount
        return self._transition(
            job_id,
            state,
            worker_id=worker_id,
            event_type=event_type,
            payload={**(payload or {}), **({"attempt": attempt_metadata} if attempt_metadata else {})},
            fields=fields,
        )

    def cancel_job(self, job_id: str) -> Job:
        job = self.get_job(job_id)
        self._require_runnable(job)
        if job.state in TERMINAL_STATES:
            return job
        if job.state == "awaiting_approval" and job.approval_batch_id:
            raise InvalidJobTransition(
                "A pending paid batch cannot be cancelled one job at a time. "
                "Cancel its exact approval batch atomically."
            )
        return self._transition(job_id, "cancelled", event_type="cancelled")

    def retry_job(self, job_id: str) -> Job:
        job = self.get_job(job_id)
        self._require_runnable(job)
        explicit_local_fresh_retry = (
            job.provider == "local_minimax_h3"
            and job.state == "failed"
            and bool(job.remote_id)
            and not job.requires_approval
            and "automatic replay is blocked" in job.error.casefold()
        )
        if job.submission_uncertain and not _uncertain_retry_safe(job.settings):
            approval = "fresh approved job" if job.requires_approval else "fresh job"
            raise InvalidJobTransition(
                "The provider may have accepted this submission but cannot reconcile or "
                f"safely replay it. Create a {approval} with a new retry reason."
            )
        if job.state == "cancelled" and job.remote_id:
            raise InvalidJobTransition(
                "A cancelled external submission cannot be replayed. Create a fresh approved batch with a new retry reason."
            )
        if _job_requires_fresh_paid_approval(job) and not job.approval_consumed_utc:
            raise InvalidJobTransition(
                "Paid work has no consumed exact approval and cannot be resumed. "
                "Create fresh jobs with an explicit retry reason and approve their exact batch."
            )
        paid_queue_authorized = False
        if _job_requires_fresh_paid_approval(job) and not job.remote_id:
            paid_queue_authorized = _paid_retry_can_reuse_consumed_approval(job)
            if not paid_queue_authorized:
                raise InvalidJobTransition(
                    "Paid work cannot be retried directly to queued without an unspent exact approval. "
                    "Create fresh jobs with an explicit retry reason and approve their exact batch."
                )
        target = "queued" if explicit_local_fresh_retry else (
            "waiting_external" if job.remote_id else "queued"
        )
        reset_fields: dict[str, object] = {
            "error": "",
            "lease_owner": "",
            "lease_expires_at": None,
        }
        if not job.remote_id or explicit_local_fresh_retry:
            reset_fields.update({"output_json": "{}", "remote_id": ""})
        if explicit_local_fresh_retry:
            reset_fields.update(
                {
                    "idempotency_key": (
                        f"{job.idempotency_key}:explicit-retry:{job.attempt_count + 1}"
                    ),
                    "submitted_utc": "",
                    "submission_started_utc": "",
                    "submission_uncertain": 0,
                }
            )
        return self._transition(
            job_id,
            target,
            event_type="retried",
            fields=reset_fields,
            payload={
                "fresh_local_submission": explicit_local_fresh_retry,
                "reason": (
                    "The operator explicitly retried a local prompt proven absent from complete history and the live queue."
                    if explicit_local_fresh_retry
                    else ""
                ),
            },
            paid_approval=paid_queue_authorized,
        )

    def record_cancelled_remote(
        self,
        job_id: str,
        *,
        remote_id: str,
        output: dict[str, Any] | None = None,
    ) -> Job:
        """Persist and audit a remote id discovered after a cancellation race."""

        now = _utc_stamp()
        output_payload = dict(output or {})
        output_payload.update(
            {
                "provider_cancel_status": "pending",
                "provider_cancel_attempts": 0,
                "provider_cancel_error": "",
            }
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state, is_archived FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                connection.rollback()
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot contact a provider."
                )
            if row["state"] != "cancelled":
                connection.rollback()
                raise InvalidJobTransition(f"Job {job_id} is not cancelled.")
            connection.execute(
                """
                UPDATE jobs
                SET remote_id = ?, output_json = ?, submitted_utc = ?,
                    submission_uncertain = 0, updated_utc = ?
                WHERE id = ? AND state = 'cancelled'
                """,
                (remote_id, _json(output_payload), now, now, job_id),
            )
            self._append_event(
                connection,
                job_id,
                "cancelled_submission_reconciled",
                "cancelled",
                {
                    "remote_id": remote_id,
                    "provider_cancel_requested": True,
                    "provider_cancel_status": "pending",
                },
                now,
            )
            connection.commit()
        return self.get_job(job_id)

    def record_provider_cancel_result(self, job_id: str, *, error: str = "") -> Job:
        """Persist whether a cancelled remote submission was actually stopped."""

        now = _utc_stamp()
        safe_error = redact_log_text(str(error or "")).strip()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                connection.rollback()
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot contact a provider."
                )
            if row["state"] != "cancelled" or not str(row["remote_id"] or ""):
                connection.rollback()
                raise InvalidJobTransition(
                    f"Job {job_id} is not a cancelled remote submission."
                )

            output_payload = _load_json(row["output_json"])
            raw_attempts = output_payload.get("provider_cancel_attempts", 0)
            try:
                attempts = max(0, int(raw_attempts)) + 1
            except (TypeError, ValueError):
                attempts = 1
            if safe_error:
                status = "unresolved"
                output_payload["provider_cancel_error"] = safe_error
                job_error = f"Provider cancellation is unresolved: {safe_error}"
                event_type = "provider_cancel_failed"
            else:
                status = "confirmed"
                output_payload["provider_cancel_error"] = ""
                existing_error = str(row["error"] or "")
                job_error = (
                    ""
                    if existing_error.startswith("Provider cancellation is unresolved:")
                    else existing_error
                )
                event_type = "provider_cancel_confirmed"
            output_payload["provider_cancel_status"] = status
            output_payload["provider_cancel_attempts"] = attempts
            connection.execute(
                """
                UPDATE jobs
                SET output_json = ?, error = ?, updated_utc = ?
                WHERE id = ? AND state = 'cancelled'
                """,
                (_json(output_payload), job_error, now, job_id),
            )
            self._append_event(
                connection,
                job_id,
                event_type,
                "cancelled",
                {
                    "remote_id": str(row["remote_id"]),
                    "provider_cancel_status": status,
                    "provider_cancel_attempt": attempts,
                    **({"error": safe_error} if safe_error else {}),
                },
                now,
            )
            connection.commit()
        return self.get_job(job_id)

    def recover_interrupted(self, *, now_epoch: float | None = None) -> list[Job]:
        self.migrate()
        cutoff = time.time() if now_epoch is None else now_epoch
        now = _utc_stamp()
        recovered_ids: list[str] = []
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM jobs
                WHERE state IN ('running', 'collecting')
                  AND is_archived = 0
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (cutoff,),
            ).fetchall()
            for row in rows:
                has_remote = bool(str(row["remote_id"] or ""))
                submission_uncertain = bool(
                    str(row["submission_started_utc"] or "") and not has_remote
                )
                target_state = "waiting_external" if row["state"] == "collecting" and has_remote else "interrupted"
                if target_state == "waiting_external":
                    message = "External poll lease expired; polling will resume safely."
                elif submission_uncertain:
                    settings = _load_json(row["settings_json"])
                    if _uncertain_retry_safe(settings):
                        message = (
                            "Worker stopped after provider submission began without recording a remote id. "
                            "The adapter supports safe replay or reconciliation."
                        )
                    else:
                        message = (
                            "Worker stopped after provider submission began without recording a remote id. "
                            "Retry is blocked; create a fresh approved job with a new retry reason."
                        )
                else:
                    message = "Worker lease expired; safe retry is available."
                connection.execute(
                    """
                    UPDATE jobs
                    SET state = ?, error = ?, lease_owner = '',
                        lease_expires_at = NULL, submission_uncertain = ?, updated_utc = ?
                    WHERE id = ?
                    """,
                    (target_state, message, int(submission_uncertain), now, row["id"]),
                )
                self._finish_open_attempt(
                    connection,
                    str(row["id"]),
                    state=target_state,
                    error=message,
                    now=now,
                )
                self._append_event(
                    connection,
                    row["id"],
                    "submission_uncertain" if submission_uncertain else "lease_expired",
                    target_state,
                    {"reason": message} if submission_uncertain else {},
                    now,
                )
                recovered_ids.append(str(row["id"]))
        return [self.get_job(job_id) for job_id in recovered_ids]

    def list_events(
        self,
        *,
        job_id: str | None = None,
        project_slug: str | None = None,
        after_id: int = 0,
        limit: int = 500,
    ) -> list[JobEvent]:
        self.migrate()
        where = ["id > ?"]
        parameters: list[object] = [max(after_id, 0)]
        if job_id:
            where.append("job_id = ?")
            parameters.append(job_id)
        if project_slug:
            where.append("job_id IN (SELECT id FROM jobs WHERE project_slug = ?)")
            parameters.append(project_slug)
        parameters.append(max(1, min(limit, 2000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM job_events
                WHERE {' AND '.join(where)}
                ORDER BY id
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_event(row) for row in rows]

    def list_attempts(self, job_id: str) -> list[JobAttempt]:
        self.migrate()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM job_attempts WHERE job_id = ? ORDER BY attempt_number",
                (job_id,),
            ).fetchall()
        return [_attempt(row) for row in rows]

    def export_project_ledger(self, project_slug: str) -> dict[str, Any]:
        """Return a project-scoped, redacted history snapshot safe for a bundle."""

        self.migrate()
        with self._connect() as connection:
            job_rows = connection.execute(
                "SELECT * FROM jobs WHERE project_slug = ? ORDER BY created_utc, id",
                (project_slug,),
            ).fetchall()
            job_ids = [str(row["id"]) for row in job_rows]
            if job_ids:
                placeholders = ", ".join("?" for _ in job_ids)
                event_rows = connection.execute(
                    f"SELECT * FROM job_events WHERE job_id IN ({placeholders}) ORDER BY id",
                    job_ids,
                ).fetchall()
                attempt_rows = connection.execute(
                    f"SELECT * FROM job_attempts WHERE job_id IN ({placeholders}) "
                    "ORDER BY job_id, attempt_number",
                    job_ids,
                ).fetchall()
            else:
                event_rows = []
                attempt_rows = []

        jobs = [_export_job(_job(row)) for row in job_rows]
        events = [
            {
                "source_id": int(row["id"]),
                "source_job_id": str(row["job_id"]),
                "event_type": redact_log_text(str(row["event_type"])),
                "state": str(row["state"]),
                "payload": _sanitize_export_value(_load_json(row["payload_json"])),
                "created_utc": str(row["created_utc"]),
            }
            for row in event_rows
        ]
        attempts = [
            {
                "source_id": int(row["id"]),
                "source_job_id": str(row["job_id"]),
                "attempt_number": int(row["attempt_number"]),
                "phase": redact_log_text(str(row["phase"])),
                "state": str(row["state"]),
                "provider": redact_log_text(str(row["provider"])),
                "remote_id": redact_log_text(str(row["remote_id"])),
                "error": redact_log_text(str(row["error"])),
                "actual_cost_amount": row["actual_cost_amount"],
                "metadata": _sanitize_export_value(_load_json(row["metadata_json"])),
                "started_utc": str(row["started_utc"]),
                "completed_utc": str(row["completed_utc"]),
            }
            for row in attempt_rows
        ]
        return {
            "ledger_version": LEDGER_EXPORT_VERSION,
            "runtime_schema_version": SCHEMA_VERSION,
            "project_slug": project_slug,
            "exported_utc": _utc_stamp(),
            "archived_only_on_import": True,
            "jobs": jobs,
            "events": events,
            "attempts": attempts,
        }

    def import_project_ledger(
        self,
        payload: dict[str, Any],
        *,
        target_slug: str,
    ) -> dict[str, Any]:
        """Import bundle history as inert records that workers and actions cannot run."""

        if payload.get("ledger_version") != LEDGER_EXPORT_VERSION:
            raise ValueError(
                f"Unsupported execution ledger version: {payload.get('ledger_version')}"
            )
        source_slug = str(payload.get("project_slug") or "").strip()
        if not source_slug:
            raise ValueError("Execution ledger is missing project_slug.")
        raw_jobs = payload.get("jobs", [])
        raw_events = payload.get("events", [])
        raw_attempts = payload.get("attempts", [])
        if not all(isinstance(value, list) for value in (raw_jobs, raw_events, raw_attempts)):
            raise ValueError("Execution ledger jobs, events, and attempts must be lists.")
        if any(not isinstance(value, dict) for value in (*raw_jobs, *raw_events, *raw_attempts)):
            raise ValueError("Execution ledger records must be JSON objects.")

        self.migrate()
        imported_utc = _utc_stamp()
        id_map: dict[str, str] = {}
        imported_jobs: list[str] = []
        imported_events = 0
        imported_attempts = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for raw in raw_jobs:
                source_job_id = str(raw.get("source_job_id") or "").strip()
                if not source_job_id or source_job_id in id_map:
                    raise ValueError("Execution ledger contains a missing or duplicate source job id.")
                new_job_id = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"mythoframe-bundle:{source_slug}:{target_slug}:{source_job_id}",
                ).hex
                if connection.execute(
                    "SELECT 1 FROM jobs WHERE id = ?", (new_job_id,)
                ).fetchone():
                    new_job_id = uuid.uuid4().hex
                id_map[source_job_id] = new_job_id

                original_state = str(raw.get("state") or "interrupted")
                state = original_state if original_state in TERMINAL_STATES else "interrupted"
                error = redact_log_text(str(raw.get("error") or ""))
                if original_state not in TERMINAL_STATES:
                    archive_note = "Imported as archived history; create a fresh job to run this work."
                    error = f"{error}\n{archive_note}".strip()
                source_key_hash = str(raw.get("idempotency_hash") or source_job_id)
                idempotency_key = (
                    f"bundle:{target_slug}:"
                    + hashlib.sha256(
                        f"{source_slug}:{source_job_id}:{source_key_hash}".encode("utf-8")
                    ).hexdigest()
                )
                while connection.execute(
                    "SELECT 1 FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone():
                    idempotency_key = f"{idempotency_key}:{uuid.uuid4().hex[:8]}"

                shot_number = _optional_int(raw.get("shot_number"))
                estimated_amount = _optional_nonnegative_float(raw.get("estimated_cost_amount"))
                actual_amount = _optional_nonnegative_float(raw.get("actual_cost_amount"))
                attempt_count = max(0, _bounded_int(raw.get("attempt_count"), default=0, maximum=100000))
                created_utc = str(raw.get("created_utc") or imported_utc)
                updated_utc = str(raw.get("updated_utc") or created_utc)
                connection.execute(
                    """
                    INSERT INTO jobs (
                        id, project_slug, kind, provider, state, input_json, output_json,
                        error, idempotency_key, attempt_count, requires_approval,
                        estimated_cost, approved_utc, remote_id, lease_owner,
                        lease_expires_at, created_utc, updated_utc, stage, shot_number,
                        input_hash, model, settings_json, max_concurrency, candidate_limit,
                        estimated_cost_amount, cost_currency, actual_cost_amount,
                        approval_token_hash, approval_expires_at, approval_consumed_utc,
                        submitted_utc, is_archived, source_job_id, imported_utc,
                        submission_started_utc, submission_uncertain
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, ?, ?, 1, ?, ?, ?, ?
                    )
                    """,
                    (
                        new_job_id,
                        target_slug,
                        redact_log_text(str(raw.get("kind") or "imported_history")),
                        redact_log_text(str(raw.get("provider") or "unknown")),
                        state,
                        _json(_dict_value(raw.get("input"))),
                        _json(_dict_value(raw.get("output"))),
                        error,
                        idempotency_key,
                        attempt_count,
                        int(bool(raw.get("requires_approval"))),
                        redact_log_text(str(raw.get("estimated_cost") or "")),
                        str(raw.get("approved_utc") or ""),
                        redact_log_text(str(raw.get("remote_id") or "")),
                        created_utc,
                        updated_utc,
                        redact_log_text(str(raw.get("stage") or "")),
                        shot_number,
                        str(raw.get("input_hash") or ""),
                        redact_log_text(str(raw.get("model") or "")),
                        _json(_dict_value(raw.get("settings"))),
                        _bounded_int(raw.get("max_concurrency"), default=1, maximum=32),
                        _bounded_int(raw.get("candidate_limit"), default=1, maximum=20),
                        estimated_amount,
                        str(raw.get("cost_currency") or "").strip().upper()[:12],
                        actual_amount,
                        str(raw.get("approval_consumed_utc") or ""),
                        str(raw.get("submitted_utc") or ""),
                        source_job_id,
                        imported_utc,
                        str(raw.get("submission_started_utc") or ""),
                        int(bool(raw.get("submission_uncertain"))),
                    ),
                )
                imported_jobs.append(new_job_id)

            used_attempts: set[tuple[str, int]] = set()
            for raw in raw_attempts:
                source_job_id = str(raw.get("source_job_id") or "")
                job_id = id_map.get(source_job_id)
                if not job_id:
                    raise ValueError("Execution attempt references an unknown source job id.")
                number = max(1, _bounded_int(raw.get("attempt_number"), default=1, maximum=100000))
                key = (job_id, number)
                if key in used_attempts:
                    raise ValueError("Execution ledger contains duplicate attempt numbers.")
                used_attempts.add(key)
                connection.execute(
                    """
                    INSERT INTO job_attempts (
                        job_id, attempt_number, phase, state, provider, remote_id,
                        error, actual_cost_amount, metadata_json, started_utc, completed_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        number,
                        redact_log_text(str(raw.get("phase") or "imported")),
                        str(raw.get("state") or "interrupted"),
                        redact_log_text(str(raw.get("provider") or "unknown")),
                        redact_log_text(str(raw.get("remote_id") or "")),
                        redact_log_text(str(raw.get("error") or "")),
                        _optional_nonnegative_float(raw.get("actual_cost_amount")),
                        _json(_dict_value(raw.get("metadata"))),
                        str(raw.get("started_utc") or imported_utc),
                        str(raw.get("completed_utc") or ""),
                    ),
                )
                imported_attempts += 1

            for raw in raw_events:
                source_job_id = str(raw.get("source_job_id") or "")
                job_id = id_map.get(source_job_id)
                if not job_id:
                    raise ValueError("Execution event references an unknown source job id.")
                connection.execute(
                    """
                    INSERT INTO job_events (job_id, event_type, state, payload_json, created_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        redact_log_text(str(raw.get("event_type") or "imported_event")),
                        str(raw.get("state") or "interrupted"),
                        _json(_dict_value(raw.get("payload"))),
                        str(raw.get("created_utc") or imported_utc),
                    ),
                )
                imported_events += 1

            for source_job_id, job_id in id_map.items():
                row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
                self._append_event(
                    connection,
                    job_id,
                    "bundle_imported",
                    str(row["state"]),
                    {
                        "source_project_slug": source_slug,
                        "source_job_id": source_job_id,
                        "archived": True,
                        "runnable": False,
                    },
                    imported_utc,
                )
                imported_events += 1
            connection.commit()

        return {
            "jobs": len(imported_jobs),
            "events": imported_events,
            "attempts": imported_attempts,
            "job_ids": imported_jobs,
            "id_map": id_map,
        }

    @staticmethod
    def _require_runnable(job: Job) -> None:
        if job.archived:
            raise InvalidJobTransition(
                "Imported bundle history is archived and cannot run. Create a fresh job instead."
            )

    def _require_consumed_paid_approval(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        provider_paid: bool = False,
    ) -> None:
        """Fail closed when paid provider I/O lacks its exact consumed approval."""

        job = _job(row)
        if not provider_paid and not _job_requires_fresh_paid_approval(job):
            return
        consumed_utc = str(row["approval_consumed_utc"] or "")
        approved_utc = str(row["approved_utc"] or "")
        if not consumed_utc or approved_utc != consumed_utc:
            raise InvalidJobTransition(
                f"Paid job {row['id']} lacks a consumed exact approval; provider submission is blocked."
            )

        batch_id = str(row["approval_batch_id"] or "")
        if not batch_id:
            return
        batch_row = connection.execute(
            "SELECT * FROM approval_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if batch_row is None:
            raise InvalidJobTransition(
                f"Paid job {row['id']} references a missing exact approval batch."
            )
        batch_consumed = str(batch_row["consumed_utc"] or "")
        if not batch_consumed or batch_consumed != consumed_utc:
            raise InvalidJobTransition(
                f"Paid job {row['id']} does not match a consumed exact approval batch."
            )
        scope = _approval_scope_from_row(batch_row)
        job_ids = tuple(scope["job_ids"])
        placeholders = ", ".join("?" for _ in job_ids)
        rows = connection.execute(
            f"SELECT * FROM jobs WHERE id IN ({placeholders})",
            job_ids,
        ).fetchall()
        _validate_approval_job_rows(
            rows,
            scope,
            approval_batch_id=batch_id,
            allowed_states=frozenset(JOB_STATES),
            allow_submission_evidence=True,
        )
        for member in rows:
            if (
                str(member["approved_utc"] or "") != batch_consumed
                or str(member["approval_consumed_utc"] or "") != batch_consumed
            ):
                raise InvalidJobTransition(
                    "Paid approval batch members do not share the exact consumed approval."
                )

    def _transition(
        self,
        job_id: str,
        state: str,
        *,
        worker_id: str | None = None,
        event_type: str,
        payload: dict[str, Any] | None = None,
        fields: dict[str, object] | None = None,
        paid_approval: bool = False,
    ) -> Job:
        if state not in JOB_STATES:
            raise ValueError(f"Unknown job state: {state}")
        self.migrate()
        now = _utc_stamp()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(f"Unknown job: {job_id}")
            if bool(row["is_archived"]):
                connection.rollback()
                raise InvalidJobTransition(
                    "Imported bundle history is archived and cannot change state."
                )
            current = str(row["state"])
            if state not in ALLOWED_TRANSITIONS[current]:
                connection.rollback()
                raise InvalidJobTransition(f"Cannot transition job {job_id} from {current} to {state}.")
            if state == "queued" and bool(row["requires_approval"]) and not paid_approval:
                raise InvalidJobTransition(
                    "Paid work can only enter the queue through a validated approval token or atomic batch."
                )
            if worker_id is not None:
                self._require_lease(row, worker_id)

            updates = dict(fields or {})
            updates["state"] = state
            updates["updated_utc"] = now
            if state not in LEASED_STATES:
                updates.setdefault("lease_owner", "")
                updates.setdefault("lease_expires_at", None)
            assignments = ", ".join(f"{name} = ?" for name in updates)
            parameters = [*updates.values(), job_id]
            connection.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", parameters)
            if state not in LEASED_STATES:
                self._finish_open_attempt(
                    connection,
                    job_id,
                    state=state,
                    error=str(updates.get("error") or ""),
                    remote_id=str(updates.get("remote_id") or row["remote_id"] or ""),
                    actual_cost_amount=(
                        float(updates["actual_cost_amount"])
                        if updates.get("actual_cost_amount") is not None
                        else None
                    ),
                    metadata=(payload or {}).get("attempt", {}),
                    now=now,
                )
            self._append_event(
                connection,
                job_id,
                event_type,
                state,
                payload or {},
                now,
            )
            connection.commit()
        return self.get_job(job_id)

    def _require_lease(self, row: sqlite3.Row, worker_id: str) -> None:
        if row["lease_owner"] != worker_id:
            raise JobLeaseError(
                f"Job {row['id']} is leased by {row['lease_owner']!r}, not {worker_id!r}."
            )

    def _append_event(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        event_type: str,
        state: str,
        payload: dict[str, Any],
        created_utc: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO job_events (job_id, event_type, state, payload_json, created_utc)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_id, event_type, state, _json(payload), created_utc),
        )

    def _start_attempt(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        attempt_number: int,
        phase: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO job_attempts (
                job_id, attempt_number, phase, state, provider, remote_id,
                started_utc
            ) VALUES (?, ?, ?, 'running', ?, ?, ?)
            """,
            (
                str(row["id"]),
                attempt_number,
                phase,
                str(row["provider"]),
                str(row["remote_id"] or ""),
                now,
            ),
        )

    def _finish_open_attempt(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        *,
        state: str,
        error: str = "",
        remote_id: str = "",
        actual_cost_amount: float | None = None,
        metadata: dict[str, Any] | None = None,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE job_attempts
            SET state = ?, error = ?, remote_id = ?, actual_cost_amount = ?,
                metadata_json = ?, completed_utc = ?
            WHERE id = (
                SELECT id FROM job_attempts
                WHERE job_id = ? AND completed_utc = ''
                ORDER BY attempt_number DESC LIMIT 1
            )
            """,
            (
                state,
                error,
                remote_id,
                actual_cost_amount,
                _json(metadata or {}),
                now,
                job_id,
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA journal_mode = WAL")
            with connection:
                yield connection
        finally:
            connection.close()


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=str(row["id"]),
        project_slug=str(row["project_slug"]),
        kind=str(row["kind"]),
        provider=str(row["provider"]),
        state=str(row["state"]),
        input=_load_json(row["input_json"]),
        output=_load_json(row["output_json"]),
        error=str(row["error"]),
        idempotency_key=str(row["idempotency_key"]),
        attempt_count=int(row["attempt_count"]),
        requires_approval=bool(row["requires_approval"]),
        estimated_cost=str(row["estimated_cost"]),
        estimated_cost_amount=(
            float(row["estimated_cost_amount"])
            if row["estimated_cost_amount"] is not None
            else None
        ),
        cost_currency=str(row["cost_currency"]),
        actual_cost_amount=(
            float(row["actual_cost_amount"])
            if row["actual_cost_amount"] is not None
            else None
        ),
        approved_utc=str(row["approved_utc"]),
        approval_expires_at=(
            float(row["approval_expires_at"])
            if row["approval_expires_at"] is not None
            else None
        ),
        approval_consumed_utc=str(row["approval_consumed_utc"]),
        approval_batch_id=str(row["approval_batch_id"]),
        remote_id=str(row["remote_id"]),
        stage=str(row["stage"]),
        shot_number=(int(row["shot_number"]) if row["shot_number"] is not None else None),
        input_hash=str(row["input_hash"]),
        model=str(row["model"]),
        settings=_load_json(row["settings_json"]),
        max_concurrency=int(row["max_concurrency"]),
        candidate_limit=int(row["candidate_limit"]),
        submitted_utc=str(row["submitted_utc"]),
        submission_started_utc=str(row["submission_started_utc"]),
        submission_uncertain=bool(row["submission_uncertain"]),
        archived=bool(row["is_archived"]),
        source_job_id=str(row["source_job_id"]),
        imported_utc=str(row["imported_utc"]),
        lease_owner=str(row["lease_owner"]),
        lease_expires_at=(
            float(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None
        ),
        created_utc=str(row["created_utc"]),
        updated_utc=str(row["updated_utc"]),
    )


def _approval_batch(row: sqlite3.Row) -> ApprovalBatch:
    scope = _approval_scope_from_row(row)
    return ApprovalBatch(
        id=str(row["id"]),
        project_slug=scope["project_slug"],
        provider=scope["provider"],
        model=scope["model"],
        stage=scope["stage"],
        job_ids=tuple(scope["job_ids"]),
        candidate_total=scope["candidate_total"],
        currency=scope["currency"],
        total_ceiling_amount=scope["total_ceiling_amount"],
        scope_hash=str(row["scope_hash"]),
        approval_expires_at=float(row["approval_expires_at"]),
        consumed_utc=str(row["consumed_utc"]),
        created_utc=str(row["created_utc"]),
        updated_utc=str(row["updated_utc"]),
    )


def approval_batch_scope(batch: ApprovalBatch) -> dict[str, Any]:
    """Return the exact JSON-safe scope a caller must echo when approving."""

    return {
        "project_slug": batch.project_slug,
        "provider": batch.provider,
        "model": batch.model,
        "stage": batch.stage,
        "job_ids": list(batch.job_ids),
        "candidate_total": batch.candidate_total,
        "currency": batch.currency,
        "total_ceiling_amount": batch.total_ceiling_amount,
    }


def _event(row: sqlite3.Row) -> JobEvent:
    return JobEvent(
        id=int(row["id"]),
        job_id=str(row["job_id"]),
        event_type=str(row["event_type"]),
        state=str(row["state"]),
        payload=_load_json(row["payload_json"]),
        created_utc=str(row["created_utc"]),
    )


def _attempt(row: sqlite3.Row) -> JobAttempt:
    return JobAttempt(
        id=int(row["id"]),
        job_id=str(row["job_id"]),
        attempt_number=int(row["attempt_number"]),
        phase=str(row["phase"]),
        state=str(row["state"]),
        provider=str(row["provider"]),
        remote_id=str(row["remote_id"]),
        error=str(row["error"]),
        actual_cost_amount=(
            float(row["actual_cost_amount"])
            if row["actual_cost_amount"] is not None
            else None
        ),
        metadata=_load_json(row["metadata_json"]),
        started_utc=str(row["started_utc"]),
        completed_utc=str(row["completed_utc"]),
    )


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_json(value: object) -> dict[str, Any]:
    loaded = json.loads(str(value or "{}"))
    return loaded if isinstance(loaded, dict) else {}


_APPROVAL_SCOPE_FIELDS = frozenset(
    {
        "project_slug",
        "provider",
        "model",
        "stage",
        "job_ids",
        "candidate_total",
        "currency",
        "total_ceiling_amount",
    }
)


def _normalize_approval_scope(scope: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(scope, dict):
        raise ValueError("approval scope must be a JSON object.")
    supplied = set(scope)
    missing = sorted(_APPROVAL_SCOPE_FIELDS - supplied)
    extra = sorted(supplied - _APPROVAL_SCOPE_FIELDS)
    if missing or extra:
        details: list[str] = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if extra:
            details.append(f"extra: {', '.join(extra)}")
        raise ValueError(f"approval scope fields must be exact ({'; '.join(details)}).")

    normalized_text: dict[str, str] = {}
    for field in ("project_slug", "provider", "model", "stage"):
        value = scope[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"approval scope {field} must be a non-empty string.")
        normalized_text[field] = value.strip()
        if len(normalized_text[field]) > 128:
            raise ValueError(f"approval scope {field} cannot exceed 128 characters.")

    raw_job_ids = scope["job_ids"]
    if not isinstance(raw_job_ids, (list, tuple)) or not raw_job_ids:
        raise ValueError("approval scope job_ids must be a non-empty list.")
    if len(raw_job_ids) > 100:
        raise ValueError("approval scope cannot contain more than 100 jobs.")
    job_ids: list[str] = []
    for raw_job_id in raw_job_ids:
        if not isinstance(raw_job_id, str) or not raw_job_id.strip():
            raise ValueError("approval scope job_ids must contain non-empty strings.")
        job_id = raw_job_id.strip()
        if len(job_id) > 128:
            raise ValueError("approval scope job IDs cannot exceed 128 characters.")
        job_ids.append(job_id)
    if len(set(job_ids)) != len(job_ids):
        raise ValueError(
            "approval scope job_ids must not contain duplicate or overlapping entries."
        )
    job_ids.sort()

    candidate_total = scope["candidate_total"]
    if isinstance(candidate_total, bool) or not isinstance(candidate_total, int):
        raise ValueError("approval scope candidate_total must be an integer.")
    if candidate_total < 1 or candidate_total > 2000:
        raise ValueError("approval scope candidate_total must be between 1 and 2000.")

    raw_ceiling = scope["total_ceiling_amount"]
    if isinstance(raw_ceiling, bool) or not isinstance(raw_ceiling, (int, float)):
        raise ValueError("approval scope total_ceiling_amount must be numeric.")
    ceiling = round(float(raw_ceiling), 6)
    if not math.isfinite(ceiling) or ceiling <= 0:
        raise ValueError("approval scope total_ceiling_amount must be finite and positive.")

    currency = scope["currency"]
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("approval scope currency must be a non-empty string.")
    normalized_currency = currency.strip().upper()
    if len(normalized_currency) > 12:
        raise ValueError("approval scope currency cannot exceed 12 characters.")

    return {
        **normalized_text,
        "job_ids": job_ids,
        "candidate_total": candidate_total,
        "currency": normalized_currency,
        "total_ceiling_amount": ceiling,
    }


def _approval_scope_hash(scope: dict[str, Any]) -> str:
    return hashlib.sha256(_json(scope).encode("utf-8")).hexdigest()


def _approval_scope_from_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        job_ids = json.loads(str(row["job_ids_json"]))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Approval batch scope is corrupt.") from exc
    scope = _normalize_approval_scope(
        {
            "project_slug": str(row["project_slug"]),
            "provider": str(row["provider"]),
            "model": str(row["model"]),
            "stage": str(row["stage"]),
            "job_ids": job_ids,
            "candidate_total": int(row["candidate_total"]),
            "currency": str(row["currency"]),
            "total_ceiling_amount": float(row["total_ceiling_amount"]),
        }
    )
    if not hmac.compare_digest(
        str(row["scope_hash"]), _approval_scope_hash(scope)
    ):
        raise RuntimeError("Approval batch immutable scope hash does not match its fields.")
    return scope


def _validate_approval_job_rows(
    rows: list[sqlite3.Row],
    scope: dict[str, Any],
    *,
    approval_batch_id: str = "",
    allowed_states: frozenset[str] = frozenset({"awaiting_approval"}),
    allow_submission_evidence: bool = False,
) -> None:
    job_ids = set(scope["job_ids"])
    if {str(row["id"]) for row in rows} != job_ids:
        raise InvalidJobTransition("Approval batch does not contain the exact durable job set.")

    candidate_total = 0
    estimated_costs: list[float] = []
    for row in rows:
        job_id = str(row["id"])
        if bool(row["is_archived"]):
            raise InvalidJobTransition(f"Approval job {job_id} is archived and cannot run.")
        if str(row["state"]) not in allowed_states:
            expected = (
                "awaiting approval"
                if allowed_states == frozenset({"awaiting_approval"})
                else "one of " + ", ".join(sorted(allowed_states))
            )
            raise InvalidJobTransition(
                f"Approval job {job_id} is {row['state']}, not {expected}."
            )
        if not bool(row["requires_approval"]):
            raise InvalidJobTransition(f"Approval job {job_id} is not marked as paid work.")
        if approval_batch_id and str(row["approval_batch_id"] or "") != approval_batch_id:
            raise InvalidJobTransition(
                f"Approval job {job_id} is not attached to the requested batch."
            )
        for field in ("project_slug", "provider", "model", "stage"):
            if str(row[field]) != scope[field]:
                raise InvalidJobTransition(
                    f"Approval job {job_id} does not match batch {field}."
                )
        if str(row["cost_currency"] or "").upper() != scope["currency"]:
            raise InvalidJobTransition(
                f"Approval job {job_id} does not match the batch currency."
            )
        if row["estimated_cost_amount"] is None:
            raise InvalidJobTransition(
                f"Approval job {job_id} has no immutable cost estimate."
            )
        estimated_cost = float(row["estimated_cost_amount"])
        if not math.isfinite(estimated_cost) or estimated_cost < 0:
            raise InvalidJobTransition(f"Approval job {job_id} has an invalid estimate.")
        estimated_costs.append(estimated_cost)
        payload = _load_json(row["input_json"])
        raw_candidates = payload.get("candidate_count")
        if isinstance(raw_candidates, bool) or not isinstance(raw_candidates, int):
            raise InvalidJobTransition(
                f"Approval job {job_id} has no exact candidate count."
            )
        if raw_candidates < 1:
            raise InvalidJobTransition(
                f"Approval job {job_id} has an invalid candidate count."
            )
        candidate_total += raw_candidates
        if not allow_submission_evidence and (
            str(row["remote_id"] or "")
            or str(row["submitted_utc"] or "")
            or str(row["submission_started_utc"] or "")
            or bool(row["submission_uncertain"])
        ):
            raise InvalidJobTransition(
                f"Approval job {job_id} already has provider-submission evidence."
            )

    if candidate_total != scope["candidate_total"]:
        raise InvalidJobTransition(
            "Approval batch candidate total does not match its durable jobs."
        )
    estimated_total = round(math.fsum(estimated_costs), 6)
    if estimated_total != scope["total_ceiling_amount"]:
        raise InvalidJobTransition(
            "Approval batch total ceiling does not match its durable job estimates."
        )


def _required_approval_token_hash(token: str) -> str:
    if not isinstance(token, str) or not token:
        raise PermissionError("Approval batch token is required.")
    return _hash_approval_token(token)


def _required_batch_identity(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"paid batch {field} must be a non-empty string.")
    normalized = value.strip()
    if len(normalized) > 128:
        raise ValueError(f"paid batch {field} cannot exceed 128 characters.")
    return normalized


def _paid_candidate_count(row: sqlite3.Row) -> int:
    raw = _load_json(row["input_json"]).get("candidate_count")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise InvalidJobTransition(
            f"Paid job {row['id']} has no valid immutable candidate count."
        )
    return raw


def _approval_ttl(value: float) -> float:
    try:
        ttl = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("approval batch ttl must be numeric.") from exc
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("approval batch ttl must be finite and positive.")
    return max(1.0, min(ttl, 3600.0))


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash_approval_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _export_job(job: Job) -> dict[str, Any]:
    return {
        "source_job_id": job.id,
        "kind": redact_log_text(job.kind),
        "provider": redact_log_text(job.provider),
        "state": job.state,
        "input": _sanitize_export_value(job.input),
        "output": _sanitize_export_value(job.output),
        "error": redact_log_text(job.error),
        "idempotency_hash": hashlib.sha256(job.idempotency_key.encode("utf-8")).hexdigest(),
        "attempt_count": job.attempt_count,
        "requires_approval": job.requires_approval,
        "estimated_cost": redact_log_text(job.estimated_cost),
        "estimated_cost_amount": job.estimated_cost_amount,
        "cost_currency": job.cost_currency,
        "actual_cost_amount": job.actual_cost_amount,
        "approved_utc": job.approved_utc,
        "approval_consumed_utc": job.approval_consumed_utc,
        "remote_id": redact_log_text(job.remote_id),
        "stage": redact_log_text(job.stage),
        "shot_number": job.shot_number,
        "input_hash": job.input_hash,
        "model": redact_log_text(job.model),
        "settings": _sanitize_export_value(job.settings),
        "max_concurrency": job.max_concurrency,
        "candidate_limit": job.candidate_limit,
        "submitted_utc": job.submitted_utc,
        "submission_started_utc": job.submission_started_utc,
        "submission_uncertain": job.submission_uncertain,
        "created_utc": job.created_utc,
        "updated_utc": job.updated_utc,
        "origin": {
            "archived": job.archived,
            "source_job_id": job.source_job_id,
            "imported_utc": job.imported_utc,
        },
    }


def _sanitize_export_value(value: Any) -> Any:
    redacted = redact_value(value)
    if isinstance(redacted, dict):
        return {str(key): _sanitize_export_value(item) for key, item in redacted.items()}
    if isinstance(redacted, list):
        return [_sanitize_export_value(item) for item in redacted]
    if isinstance(redacted, str):
        return redact_log_text(redacted)
    if redacted is None or isinstance(redacted, (bool, int, float)):
        return redacted
    return redact_log_text(str(redacted))


def _job_requires_fresh_paid_approval(job: Job) -> bool:
    return bool(
        job.requires_approval
        or job.approval_batch_id
        or job.approved_utc
        or job.approval_consumed_utc
        or job.input.get("paid")
        or job.settings.get("paid")
        or (
            job.estimated_cost_amount is not None
            and job.estimated_cost_amount > 0
        )
        or (job.actual_cost_amount is not None and job.actual_cost_amount > 0)
    )


def _paid_retry_can_reuse_consumed_approval(job: Job) -> bool:
    """Return whether retry is still the exact work covered by consumed approval."""

    if not job.approval_consumed_utc:
        return False
    if job.submission_uncertain:
        return _uncertain_retry_safe(job.settings)
    return not job.submission_started_utc and not job.submitted_utc


def _uncertain_retry_safe(settings: dict[str, Any]) -> bool:
    return bool(
        settings.get("idempotent_submit")
        or settings.get("supports_submission_reconciliation")
    )


def _safe_reason_code(value: str) -> str:
    normalized = "".join(
        character if character.isalnum() or character in "._:-" else "_"
        for character in value.strip()
    )[:120]
    return normalized or "provider_submission_interrupted"


def _dict_value(value: Any) -> dict[str, Any]:
    sanitized = _sanitize_export_value(value)
    return sanitized if isinstance(sanitized, dict) else {}


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected an integer, got {value!r}.") from exc


def _bounded_int(value: Any, *, default: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected an integer, got {value!r}.") from exc
    return max(1 if default > 0 else 0, min(parsed, maximum))


def _optional_nonnegative_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected a number, got {value!r}.") from exc
    if parsed < 0:
        raise ValueError("Cost values cannot be negative.")
    return parsed


def make_idempotency_key(
    *,
    project_slug: str,
    stage: str,
    shot_number: int | None,
    input_hash: str,
    provider: str,
    model: str,
) -> str:
    """Build the stable paid-submission identity required by the worker."""

    parts = (
        project_slug.strip(),
        stage.strip(),
        str(shot_number or 0),
        input_hash.strip().lower(),
        provider.strip().lower(),
        model.strip().lower(),
    )
    if not all((parts[0], parts[1], parts[3], parts[4], parts[5])):
        raise ValueError("Idempotency identity requires project, stage, input hash, provider, and model.")
    return ":".join(parts)
