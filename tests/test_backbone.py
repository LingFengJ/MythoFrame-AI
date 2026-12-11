from __future__ import annotations

import sys
import shutil
import json
import hashlib
import os
import sqlite3
import subprocess
import errno
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from io import BytesIO
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mythoframe.assets import asset_path
from mythoframe.application import (
    create_next_stage_request,
    enqueue_simulated_external_batch,
    enqueue_stage_job,
    estimate_simulated_external_batch,
    list_project_summaries,
    project_snapshot,
)
from mythoframe.artifacts import apply_stage_output
from mythoframe.bundle import pack_project, unpack_project
from mythoframe.diagnostics import has_failures, run_doctor
from mythoframe.demo_fixture import FIXTURE_SHOTS, init_demo_fixture
from mythoframe.jobs import InvalidJobTransition, JobStore
from mythoframe.manual_queue import collect_response, create_request, is_ready, list_completed
from mythoframe.cli import main
from mythoframe.media import import_asset, list_asset_candidates, missing_media, set_asset_status
from mythoframe.output_tools import inspect_stage_output, repair_stage_output
from mythoframe.pilot import init_pilot_project
from mythoframe.planning import (
    PlanningValidationError,
    list_history,
    planning_payload,
    restore_history,
    save_characters,
    save_shots,
    save_story,
)
from mythoframe.prompts import render_stage_prompt
from mythoframe.project import ProjectSpec, init_project, project_dir, validate_project
from mythoframe.provider_runtime import (
    ProviderRegistry,
    ProviderSettings,
    ProviderSubmission,
    redact_log_text,
    redact_value,
)
from mythoframe.providers import ApiCommandProvider
from mythoframe.renderer import render_rough_cut
from mythoframe.review import (
    apply_output as apply_review_output,
    collect_request as collect_review_request,
    inspect_output as inspect_review_output,
    restore_output_backup,
    save_response,
)
from mythoframe.schemas import OUTPUT_MARKER
from mythoframe.subtitles import export_subtitles
from mythoframe.storage import (
    ProjectLockTimeout,
    RevisionConflict,
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)
from mythoframe.uploads import StorageFullError, cleanup_staging, stage_upload
from mythoframe.workflow import next_stage, stage_statuses
from mythoframe.webapp import create_server
from mythoframe.worker import AdapterResult, LocalWorker


class BackboneTests(TestCase):
    def test_init_project_creates_required_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")

            self.assertTrue((path / "source_brief.md").exists())
            self.assertTrue((path / "adaptation.md").exists())
            self.assertTrue((path / "project_bible.json").exists())
            self.assertTrue((path / "shot_table.csv").exists())
            self.assertEqual(validate_project(path), [])

    def test_manual_request_collects_response(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")

            record = create_request(path, "script", "Write a test script.")
            self.assertFalse(is_ready(record.response_path))

            record.response_path.write_text(
                f"Header\n{OUTPUT_MARKER}\nGenerated script.",
                encoding="utf-8",
            )
            self.assertTrue(is_ready(record.response_path))

            output = collect_response(path, record.request_id)
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "Generated script.")
            self.assertFalse(record.response_path.exists())
            self.assertTrue((path / "requests" / "completed" / record.response_path.name).exists())

    def test_cli_init_and_validate(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertEqual(
                main(["--root", tmp, "init", "pilot", "--title", "Pilot"]),
                0,
            )
            self.assertEqual(main(["--root", tmp, "validate", "pilot"]), 0)

    def test_stage_prompt_renders_project_context(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(__file__).resolve().parents[1]
            project_root = Path(tmp)
            init_project(project_root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(project_root, "pilot")

            prompt = render_stage_prompt(root, path, "script")

            self.assertIn("MythoFrame Stage Prompt: Script", prompt)
            self.assertIn("Pilot Source Brief", prompt)
            self.assertIn("60-90 second", prompt)

    def test_cli_request_stage_creates_metadata_request(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))

            self.assertEqual(
                main(
                    [
                        "--root",
                        tmp,
                        "request-stage",
                        "pilot",
                        "script",
                        "--target-site",
                        "ChatGPT",
                    ]
                ),
                0,
            )

            pending = project_dir(root, "pilot") / "requests" / "pending"
            request_files = list(pending.glob("*.request.md"))
            self.assertEqual(len(request_files), 1)
            request_text = request_files[0].read_text(encoding="utf-8")
            self.assertIn("- Target Site: ChatGPT", request_text)
            self.assertIn("- Expected Format: markdown", request_text)
            self.assertIn("- Cost Policy: manual_file/codex_web by default", request_text)
            self.assertIn("## Acceptance Checklist", request_text)
            self.assertIn("MythoFrame Stage Prompt: Script", request_text)

    def test_cli_request_stage_uses_seedance_first_provider_defaults(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))

            self.assertEqual(main(["--root", tmp, "request-stage", "pilot", "video_prompts"]), 0)

            pending = project_dir(root, "pilot") / "requests" / "pending"
            request_text = next(pending.glob("*.request.md")).read_text(encoding="utf-8")
            self.assertIn("- Provider Profile: seedance-first", request_text)
            self.assertIn("- Target Site: Dreamina Seedance 2.0 first; Runway paid fallback", request_text)
            self.assertIn("- Target Model: Seedance 2.0", request_text)

    def test_cli_request_stage_allows_provider_override(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))

            self.assertEqual(
                main(
                    [
                        "--root",
                        tmp,
                        "request-stage",
                        "pilot",
                        "image_prompts",
                        "--target-site",
                        "Seedream",
                    ]
                ),
                0,
            )

            pending = project_dir(root, "pilot") / "requests" / "pending"
            request_text = next(pending.glob("*.request.md")).read_text(encoding="utf-8")
            self.assertIn("- Provider Profile: seedance-first", request_text)
            self.assertIn("- Target Site: Seedream", request_text)
            self.assertNotIn("- Target Site: ChatGPT Images", request_text)

    def test_cli_request_uses_provider_defaults(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))

            self.assertEqual(
                main(
                    [
                        "--root",
                        tmp,
                        "request",
                        "pilot",
                        "script",
                        "--prompt",
                        "Write a short test script.",
                    ]
                ),
                0,
            )

            pending = project_dir(root, "pilot") / "requests" / "pending"
            request_text = next(pending.glob("*.request.md")).read_text(encoding="utf-8")
            self.assertIn("- Provider Profile: seedance-first", request_text)
            self.assertIn("- Target Site: ChatGPT web or OpenAI", request_text)

    def test_local_dashboard_reads_projects_and_creates_next_request(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            project = init_pilot_project(root)

            summaries = list_project_summaries(root)
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0]["slug"], "pilot-scene")

            snapshot = project_snapshot(project)
            self.assertEqual(snapshot["title"], "Pilot Scene: The Last Lantern")
            self.assertEqual(snapshot["next_stage"]["stage"], "edit_plan")
            self.assertEqual(snapshot["progress"], {"ready": 7, "total": 8})
            planning = planning_payload(project)
            self.assertEqual(len(planning["characters"]), 1)
            self.assertEqual(planning["characters"][0]["id"], "courier")
            self.assertEqual([row["shot_number"] for row in planning["shots"]], ["1", "2", "3", "4", "5"])
            self.assertEqual(sum(float(row["duration"].rstrip("s")) for row in planning["shots"]), 15.0)

            request = create_next_stage_request(root, "pilot-scene", mode="codex_web")
            self.assertIsNotNone(request)
            self.assertEqual(request.stage, "edit_plan")
            self.assertEqual(request.mode, "codex_web")
            self.assertTrue(request.request_path.exists())

    def test_atomic_write_revision_and_conflict_detection(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            project = project_dir(root, "pilot")
            original_revision = project_revision(project)

            source = project / "source_brief.md"
            atomic_write_text(source, source.read_text(encoding="utf-8") + "\nNew note.\n")
            current_revision = project_revision(project)

            self.assertNotEqual(original_revision, current_revision)
            self.assertEqual(assert_project_revision(project, current_revision), current_revision)
            with self.assertRaises(RevisionConflict):
                assert_project_revision(project, original_revision)
            self.assertEqual(list(project.glob(f".{source.name}.*.tmp")), [])

    def test_project_lock_times_out_during_concurrent_write(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "projects" / "pilot"
            entered = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with project_lock(project):
                    entered.set()
                    release.wait(timeout=2)

            thread = threading.Thread(target=hold_lock, daemon=True)
            thread.start()
            self.assertTrue(entered.wait(timeout=1))
            try:
                with self.assertRaises(ProjectLockTimeout):
                    with project_lock(project, timeout=0.05):
                        pass
            finally:
                release.set()
                thread.join(timeout=2)

    def test_job_store_migrates_deduplicates_and_records_lifecycle(self) -> None:
        with TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            self.assertEqual(store.schema_version(), 5)

            created = store.create_job(
                project_slug="pilot",
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key="pilot:fixture-image:shot-1:v1",
            )
            duplicate = store.create_job(
                project_slug="pilot",
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key="pilot:fixture-image:shot-1:v1",
            )
            self.assertEqual(created.id, duplicate.id)
            self.assertEqual(len(store.list_jobs()), 1)

            leased = store.lease_next("worker-a", lease_seconds=30)
            self.assertIsNotNone(leased)
            self.assertEqual(leased.state, "running")
            self.assertEqual(leased.attempt_count, 1)
            completed = store.transition(
                leased.id,
                "succeeded",
                worker_id="worker-a",
                event_type="fixture_created",
                output={"candidate_id": "shot_001_fixture"},
            )
            self.assertEqual(completed.output["candidate_id"], "shot_001_fixture")
            self.assertEqual(store.list_attempts(completed.id)[0].state, "succeeded")
            self.assertEqual(
                [event.event_type for event in store.list_events(job_id=created.id)],
                ["created", "leased", "fixture_created"],
            )
            with self.assertRaises(InvalidJobTransition):
                store.retry_job(completed.id)

    def test_job_store_approval_expired_lease_recovery_and_retry(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            pending = store.create_job(
                project_slug="pilot",
                kind="external_video",
                provider="paid-example",
                input={"shot_number": 1},
                idempotency_key="pilot:external-video:shot-1:v1",
                requires_approval=True,
                estimated_cost="<= 1 credit",
                approval_token="legacy-single-job-approval",
            )
            self.assertEqual(pending.state, "awaiting_approval")
            approved = store.approve_job(pending.id, "legacy-single-job-approval")
            self.assertEqual(approved.state, "queued")
            leased = store.lease_next("worker-a", lease_seconds=0)
            self.assertEqual(leased.id, pending.id)

            recovered = store.recover_interrupted(now_epoch=leased.lease_expires_at + 1)
            self.assertEqual([job.id for job in recovered], [pending.id])
            self.assertEqual(recovered[0].state, "interrupted")
            retried = store.retry_job(pending.id)
            self.assertEqual(retried.state, "queued")
            self.assertEqual(retried.attempt_count, 1)

            reopened = JobStore(root)
            self.assertEqual(reopened.get_job(pending.id).state, "queued")
            self.assertTrue((root / ".mythoframe" / "runtime.sqlite3").exists())

    def test_job_store_migrates_v1_database_without_losing_jobs(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".mythoframe"
            runtime.mkdir(parents=True)
            database = runtime / "runtime.sqlite3"
            connection = sqlite3.connect(database)
            try:
                connection.executescript(
                    """
                    CREATE TABLE jobs (
                        id TEXT PRIMARY KEY, project_slug TEXT NOT NULL, kind TEXT NOT NULL,
                        provider TEXT NOT NULL, state TEXT NOT NULL, input_json TEXT NOT NULL,
                        output_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
                        idempotency_key TEXT NOT NULL UNIQUE, attempt_count INTEGER NOT NULL DEFAULT 0,
                        requires_approval INTEGER NOT NULL DEFAULT 0, estimated_cost TEXT NOT NULL DEFAULT '',
                        approved_utc TEXT NOT NULL DEFAULT '', remote_id TEXT NOT NULL DEFAULT '',
                        lease_owner TEXT NOT NULL DEFAULT '', lease_expires_at REAL,
                        created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
                    );
                    CREATE TABLE job_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                        event_type TEXT NOT NULL, state TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}', created_utc TEXT NOT NULL
                    );
                    INSERT INTO jobs (
                        id, project_slug, kind, provider, state, input_json, idempotency_key,
                        created_utc, updated_utc
                    ) VALUES ('legacy', 'pilot', 'legacy_kind', 'manual_file', 'queued', '{}',
                              'legacy-key', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                    PRAGMA user_version = 1;
                    """
                )
                connection.commit()
            finally:
                connection.close()
            store = JobStore(root)
            store.migrate()
            self.assertEqual(store.schema_version(), 5)
            legacy = store.get_job("legacy")
            self.assertEqual(legacy.input_hash, "")
            self.assertEqual(legacy.settings, {})
            self.assertFalse(legacy.archived)
            leased = store.lease_next("migration-worker")
            self.assertEqual(leased.id, "legacy")
            self.assertEqual(store.list_attempts("legacy")[0].phase, "execute")

    def test_external_batch_requires_token_and_survives_worker_restart(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            estimate = estimate_simulated_external_batch(
                root,
                "pilot",
                stage="video",
                shot_numbers=[1],
                candidate_count=2,
            )
            self.assertEqual(estimate["estimated_cost_amount"], 0.5)
            with self.assertRaisesRegex(ValueError, "candidate_count"):
                estimate_simulated_external_batch(
                    root,
                    "pilot",
                    stage="video",
                    shot_numbers=[1],
                    candidate_count=99,
                )
            batch = enqueue_simulated_external_batch(
                root,
                "pilot",
                stage="video",
                shot_numbers=[1],
                candidate_count=2,
                simulation={"polls_before_ready": 1},
            )
            store = JobStore(root)
            job = batch["jobs"][0]
            self.assertEqual(job.state, "awaiting_approval")
            with self.assertRaisesRegex(PermissionError, "Invalid approval"):
                store.approve_job(job.id, "wrong-token")
            approved = store.approve_job(job.id, batch["approval_token"])
            self.assertEqual(approved.state, "queued")
            submitted = LocalWorker(root, store=store, worker_id="submitter").run_once()
            self.assertEqual(submitted.state, "waiting_external")
            self.assertTrue(submitted.remote_id.startswith("sim-"))

            restarted = LocalWorker(root, store=JobStore(root), worker_id="collector")
            self.assertEqual(restarted.run_once().state, "waiting_external")
            completed = restarted.run_once()
            self.assertEqual(completed.state, "succeeded")
            self.assertEqual(completed.actual_cost_amount, 0.5)
            attempts = store.list_attempts(job.id)
            self.assertEqual([item.phase for item in attempts], ["execute", "poll_collect", "poll_collect"])
            inspection = ProviderRegistry(root).external("simulated_external").inspection(completed.remote_id)
            self.assertEqual(inspection["submit_count"], 1)
            self.assertEqual(inspection["collect_count"], 1)

    def test_paid_approval_token_is_hashed_expiring_and_single_use(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            token = "one-time-approval-token"
            job = store.create_job(
                project_slug="pilot",
                kind="external:image",
                provider="simulated_external",
                input={},
                idempotency_key="approval-expiry",
                requires_approval=True,
                approval_token=token,
                approval_ttl_seconds=1,
            )
            raw_database = store.path.read_bytes()
            self.assertNotIn(token.encode("utf-8"), raw_database)
            with patch("mythoframe.jobs.time.time", return_value=job.approval_expires_at + 1):
                with self.assertRaisesRegex(PermissionError, "expired"):
                    store.approve_job(job.id, token)
            refreshed = store.refresh_approval_token(job.id, token, ttl_seconds=60)
            approved = store.approve_job(refreshed.id, token)
            self.assertEqual(approved.state, "queued")
            with self.assertRaises(InvalidJobTransition):
                store.approve_job(approved.id, token)

    def test_stage_job_idempotency_includes_canonical_input_provider_and_model(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_root = Path(__file__).resolve().parents[1]
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            first = enqueue_stage_job(
                root,
                "pilot",
                "adaptation",
                mode="manual_file",
                input={"target_model": "model-a"},
            )
            duplicate = enqueue_stage_job(
                root,
                "pilot",
                "adaptation",
                mode="manual_file",
                input={"target_model": "model-a"},
            )
            self.assertEqual(first.id, duplicate.id)
            self.assertIn("manual_file:model-a", first.idempotency_key)
            (project_dir(root, "pilot") / "source_brief.md").write_text(
                "# Changed canonical source\n",
                encoding="utf-8",
            )
            changed = enqueue_stage_job(
                root,
                "pilot",
                "adaptation",
                mode="manual_file",
                input={"target_model": "model-a"},
            )
            self.assertNotEqual(first.id, changed.id)
            model_changed = enqueue_stage_job(
                root,
                "pilot",
                "adaptation",
                mode="manual_file",
                input={"target_model": "model-b"},
            )
            self.assertNotEqual(changed.id, model_changed.id)

    def test_external_submit_and_poll_timeouts_replay_without_duplicate_submission(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            batch = enqueue_simulated_external_batch(
                root,
                "pilot",
                stage="image",
                shot_numbers=[1],
                simulation={
                    "submit_timeout_once": True,
                    "poll_timeout_once": True,
                    "polls_before_ready": 0,
                },
            )
            store = JobStore(root)
            job = store.approve_job(batch["jobs"][0].id, batch["approval_token"])
            worker = LocalWorker(root, store=store, worker_id="resilient")
            failed = worker.run_once()
            self.assertEqual(failed.state, "failed")
            store.retry_job(job.id)
            submitted = worker.run_once()
            self.assertEqual(submitted.state, "waiting_external")
            inspection = ProviderRegistry(root).external("simulated_external").inspection(submitted.remote_id)
            self.assertEqual(inspection["submit_count"], 1)
            deferred = worker.run_once()
            self.assertEqual(deferred.state, "waiting_external")
            self.assertIn("TimeoutError", deferred.error)
            completed = worker.run_once()
            self.assertEqual(completed.state, "succeeded")
            self.assertEqual(
                ProviderRegistry(root).external("simulated_external").inspection(completed.remote_id)["submit_count"],
                1,
            )

    def test_external_poll_lease_recovers_without_user_retry(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            batch = enqueue_simulated_external_batch(
                root,
                "pilot",
                stage="video",
                shot_numbers=[1],
                simulation={"polls_before_ready": 0},
            )
            store = JobStore(root)
            store.approve_job(batch["jobs"][0].id, batch["approval_token"])
            submitted = LocalWorker(root, store=store, worker_id="submitter").run_once()
            leased = store.lease_next_external("dead-poller", lease_seconds=0)
            recovered = store.recover_interrupted(now_epoch=leased.lease_expires_at + 1)
            self.assertEqual(recovered[0].state, "waiting_external")
            completed = LocalWorker(root, store=store, worker_id="replacement").run_once()
            self.assertEqual(completed.state, "succeeded")
            self.assertEqual(completed.remote_id, submitted.remote_id)

    def test_duplicate_external_collect_is_idempotent_after_process_exit(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            batch = enqueue_simulated_external_batch(
                root,
                "pilot",
                stage="image",
                shot_numbers=[1],
                simulation={"polls_before_ready": 0},
            )
            store = JobStore(root)
            store.approve_job(batch["jobs"][0].id, batch["approval_token"])
            submitted = LocalWorker(root, store=store, worker_id="submitter").run_once()
            provider = ProviderRegistry(root).external("simulated_external")
            self.assertEqual(provider.poll(submitted.remote_id).state, "ready")
            provider.collect(submitted.remote_id)
            completed = LocalWorker(root, store=store, worker_id="after-crash").run_once()
            self.assertEqual(completed.state, "succeeded")
            inspection = provider.inspection(submitted.remote_id)
            self.assertEqual(inspection["collect_count"], 1)
            self.assertEqual(inspection["collect_request_count"], 2)

    def test_missing_and_malformed_external_results_fail_without_canonical_changes(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            project = project_dir(root, "pilot")
            original_revision = project_revision(project)
            store = JobStore(root)
            for shot, simulation, expected in (
                (1, {"polls_before_ready": 0, "missing_download": True}, "FileNotFoundError"),
                (2, {"polls_before_ready": 0, "malformed_output": True}, "malformed output"),
            ):
                batch = enqueue_simulated_external_batch(
                    root,
                    "pilot",
                    stage="video",
                    shot_numbers=[shot],
                    simulation=simulation,
                )
                job = store.approve_job(batch["jobs"][0].id, batch["approval_token"])
                worker = LocalWorker(root, store=store, worker_id=f"failure-{shot}")
                self.assertEqual(worker.run_once().state, "waiting_external")
                failed = worker.run_once()
                self.assertEqual(failed.state, "failed")
                self.assertIn(expected, failed.error)
                self.assertEqual(store.get_job(job.id).actual_cost_amount, None)
            self.assertEqual(project_revision(project), original_revision)

    def test_provider_concurrency_blocks_new_submission_until_slot_is_free(self) -> None:
        with TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            first = store.create_job(
                project_slug="pilot", kind="external:image", provider="one-at-a-time",
                input={}, idempotency_key="concurrency-1", max_concurrency=1,
            )
            second = store.create_job(
                project_slug="pilot", kind="external:image", provider="one-at-a-time",
                input={}, idempotency_key="concurrency-2", max_concurrency=1,
            )
            leased = store.lease_next("worker")
            self.assertEqual(leased.id, first.id)
            store.transition(
                leased.id, "waiting_external", worker_id="worker",
                remote_id="remote-1", event_type="submitted",
            )
            self.assertIsNone(store.lease_next("worker"))
            store.cancel_job(first.id)
            self.assertEqual(store.lease_next("worker").id, second.id)

    def test_external_cancellation_race_records_and_cancels_discovered_remote_job(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            created = store.create_job(
                project_slug="pilot",
                kind="external:video",
                provider="simulated_external",
                input={},
                idempotency_key="cancel-race",
            )
            leased = store.lease_next("race-worker")
            worker = LocalWorker(root, store=store, worker_id="race-worker")
            provider = worker.providers.external("simulated_external")

            def submit_then_cancel(job: object) -> AdapterResult:
                submission = provider.submit(idempotency_key=created.idempotency_key, input={})
                store.cancel_job(created.id)
                return AdapterResult(
                    "waiting_external",
                    {"submitted": True},
                    "external_submitted",
                    remote_id=submission.remote_id,
                )

            cancelled = worker._run_leased(leased, submit_then_cancel)
            self.assertEqual(cancelled.state, "cancelled")
            self.assertTrue(cancelled.remote_id.startswith("sim-"))
            self.assertTrue(provider.inspection(cancelled.remote_id)["cancelled"])
            with self.assertRaisesRegex(InvalidJobTransition, "fresh approved batch"):
                store.retry_job(cancelled.id)

    def test_paid_cancellation_race_persists_failure_and_operator_can_retry_cancel(self) -> None:
        class RacePaidProvider:
            def __init__(self, store: JobStore) -> None:
                self.store = store
                self.job_id = ""
                self.submit_count = 0
                self.cancel_count = 0
                self.fail_cancel = True
                self.remote_active = False
                self.settings = ProviderSettings(
                    provider_id="race_paid",
                    model="race-v1",
                    paid=True,
                    unit_cost=1.0,
                )

            def submit(
                self,
                *,
                idempotency_key: str,
                input: dict[str, object],
            ) -> ProviderSubmission:
                self.submit_count += 1
                self.remote_active = True
                self.store.cancel_job(self.job_id)
                return ProviderSubmission("race-remote-1")

            def cancel(self, remote_id: str) -> None:
                self.cancel_count += 1
                if self.fail_cancel:
                    raise TimeoutError("provider cancel timed out")
                self.remote_active = False

        class RaceRegistry:
            def __init__(self, provider: RacePaidProvider) -> None:
                self.provider = provider

            def external(self, provider_id: str) -> RacePaidProvider:
                self.assert_provider(provider_id)
                return self.provider

            def assert_provider(self, provider_id: str) -> None:
                if provider_id != self.provider.settings.provider_id:
                    raise KeyError(provider_id)

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="cancel-race", title="Cancel Race"))
            store = JobStore(root)
            provider = RacePaidProvider(store)
            token = "paid-cancel-race-approval"
            job = store.create_job(
                project_slug="cancel-race",
                kind="external:video",
                provider=provider.settings.provider_id,
                input={"candidate_count": 1},
                idempotency_key="cancel-race:video:1:race-v1",
                requires_approval=True,
                estimated_cost_amount=1.0,
                cost_currency="USD",
                approval_token=token,
                model=provider.settings.model,
                settings=provider.settings.public_payload(),
            )
            provider.job_id = job.id
            store.approve_job(job.id, token)
            worker = LocalWorker(
                root,
                store=store,
                worker_id="cancel-race-worker",
                providers=RaceRegistry(provider),
            )

            unresolved = worker.run_once()

            self.assertIsNotNone(unresolved)
            assert unresolved is not None
            self.assertEqual(unresolved.state, "cancelled")
            self.assertEqual(unresolved.remote_id, "race-remote-1")
            self.assertEqual(
                unresolved.output["provider_cancel_status"],
                "unresolved",
            )
            self.assertEqual(unresolved.output["provider_cancel_attempts"], 1)
            self.assertIn("provider cancel timed out", unresolved.error)
            self.assertEqual(provider.submit_count, 1)
            self.assertEqual(provider.cancel_count, 1)
            self.assertTrue(provider.remote_active)
            self.assertIn(
                "provider_cancel_failed",
                [event.event_type for event in store.list_events(job_id=job.id)],
            )

            provider.fail_cancel = False
            confirmed = worker.cancel_job(job.id)

            self.assertEqual(confirmed.state, "cancelled")
            self.assertEqual(confirmed.output["provider_cancel_status"], "confirmed")
            self.assertEqual(confirmed.output["provider_cancel_attempts"], 2)
            self.assertEqual(confirmed.error, "")
            self.assertEqual(provider.submit_count, 1)
            self.assertEqual(provider.cancel_count, 2)
            self.assertFalse(provider.remote_active)
            self.assertIn(
                "provider_cancel_confirmed",
                [event.event_type for event in store.list_events(job_id=job.id)],
            )
            self.assertIsNone(worker.run_once())
            self.assertEqual(provider.submit_count, 1)
            self.assertEqual(worker.cancel_job(job.id), confirmed)
            self.assertEqual(provider.cancel_count, 2)

    def test_api_command_is_allowlisted_argument_fixed_and_logs_are_redacted(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = root / "provider-wrapper.exe"
            wrapper.write_bytes(b"fixture executable")
            prompt = root / "prompt.md"
            prompt.write_text("Generate a fixture.", encoding="utf-8")
            output = root / "output.md"
            secret = "super-secret-token-value"

            def fake_run(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                self.assertFalse(kwargs["shell"])
                self.assertEqual(arguments[1::2][:3], ["--prompt", "--output", "--request-id"])
                Path(arguments[4]).write_text("generated", encoding="utf-8")
                return subprocess.CompletedProcess(arguments, 0, stdout=f"used {secret}", stderr="")

            environment = {
                "MYTHOFRAME_API_COMMAND": str(wrapper),
                "MYTHOFRAME_API_COMMAND_ALLOWLIST": str(wrapper),
                "MYTHOFRAME_API_COMMAND_TIMEOUT": "30",
                "TEST_API_TOKEN": secret,
            }
            with patch.dict(os.environ, environment, clear=False):
                with patch("mythoframe.providers.subprocess.run", side_effect=fake_run):
                    result = ApiCommandProvider().generate(
                        prompt,
                        output,
                        request_id="job-123",
                    )
                log = result.log_path.read_text(encoding="utf-8")
                self.assertNotIn(secret, log)
                self.assertIn("[redacted]", log)
                with patch.dict(os.environ, {"MYTHOFRAME_API_COMMAND_ALLOWLIST": ""}):
                    with self.assertRaises(PermissionError):
                        ApiCommandProvider().generate(prompt, output, request_id="job-124")
            self.assertEqual(redact_value({"api_key": secret, "model": "safe"})["api_key"], "[redacted]")

    def test_demo_fixture_worker_imports_images_without_duplicates(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_demo_fixture(root)
            store = JobStore(root)
            jobs = [
                store.create_job(
                    project_slug=path.name,
                    kind="fixture_image",
                    provider="demo_fixture",
                    input={"shot_number": shot},
                    idempotency_key=f"{path.name}:fixture-image:{shot}:v1",
                )
                for shot in FIXTURE_SHOTS
            ]
            worker = LocalWorker(root, store=store, worker_id="test-worker")
            self.assertEqual(worker.run_once().state, "succeeded")
            self.assertEqual(worker.run_once().state, "succeeded")
            self.assertIsNone(worker.run_once())

            candidates = list_asset_candidates(path)
            self.assertEqual(len(candidates), 2)
            self.assertTrue(all((path / str(item["path"])).exists() for item in candidates))
            duplicate = store.create_job(
                project_slug=path.name,
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key=f"{path.name}:fixture-image:1:v1",
            )
            self.assertEqual(duplicate.id, jobs[0].id)
            self.assertEqual(len(store.list_jobs()), 2)

    def test_worker_recovers_expired_fixture_job_and_replays_safely(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_demo_fixture(root)
            store = JobStore(root)
            created = store.create_job(
                project_slug=path.name,
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key=f"{path.name}:fixture-image:1:recovery",
            )
            leased = store.lease_next("dead-worker", lease_seconds=0)
            self.assertEqual(leased.id, created.id)
            worker = LocalWorker(root, store=store, worker_id="replacement-worker")
            self.assertIsNone(worker.run_once())
            self.assertEqual(store.get_job(created.id).state, "interrupted")
            store.retry_job(created.id)

            completed = worker.run_once()
            self.assertEqual(completed.state, "succeeded")
            self.assertEqual(completed.attempt_count, 2)
            self.assertEqual(len(list_asset_candidates(path)), 1)

    def test_manual_stage_job_waits_for_user_then_collects_response(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_root = Path(__file__).resolve().parents[1]
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_pilot_project(root)
            store = JobStore(root)
            job = store.create_job(
                project_slug="pilot-scene",
                kind="stage:adaptation",
                provider="manual_file",
                input={},
                idempotency_key="pilot-scene:adaptation:manual:v1",
            )
            worker = LocalWorker(root, store=store, worker_id="manual-worker")

            waiting = worker.run_once()
            self.assertEqual(waiting.state, "waiting_for_user")
            response = Path(str(waiting.output["response_path"]))
            response.write_text(
                f"Response\n{OUTPUT_MARKER}\n# Adaptation\n\nA concise scene.",
                encoding="utf-8",
            )
            collect_review_request(
                project_dir(root, "pilot-scene"),
                str(waiting.output["request_id"]),
                expected_revision=project_revision(project_dir(root, "pilot-scene")),
            )
            self.assertIsNone(worker.run_once())
            completed = store.get_job(job.id)
            self.assertEqual(completed.state, "succeeded")
            self.assertTrue(
                (project_dir(root, "pilot-scene") / str(completed.output["output_path"])).exists()
            )

    def test_live_worker_heartbeat_prevents_false_interruption(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_demo_fixture(root)
            store = JobStore(root)
            job = store.create_job(
                project_slug=path.name,
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key="heartbeat-test",
            )
            worker = LocalWorker(
                root,
                store=store,
                worker_id="heartbeat-worker",
                lease_seconds=0.15,
            )

            def slow_adapter(_job):
                time.sleep(0.45)
                return AdapterResult("succeeded", {"ok": True})

            with patch.object(worker, "_execute", side_effect=slow_adapter):
                thread = threading.Thread(target=worker.run_once)
                thread.start()
                time.sleep(0.28)
                self.assertEqual(store.recover_interrupted(), [])
                self.assertEqual(store.get_job(job.id).state, "running")
                thread.join(timeout=2)
            self.assertEqual(store.get_job(job.id).state, "succeeded")

    def test_planning_editors_are_revision_protected_and_restore_history(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            original = planning_payload(path)
            revision = project_revision(path)
            story = save_story(
                path,
                {
                    **original,
                    "source_brief": "# Original scene\n\nA rights-cleared test.",
                    "title": "Edited Pilot",
                    "rights_status": "original_project_material",
                    "source": {
                        "title": "Original scene",
                        "creator": "Test creator",
                        "rights_status": "owned",
                        "license": "all rights held",
                        "reference_url": "",
                        "notes": "test only",
                    },
                },
                expected_revision=revision,
            )
            self.assertEqual(
                json.loads((path / "project_bible.json").read_text(encoding="utf-8"))["project"]["title"],
                "Edited Pilot",
            )
            with self.assertRaises(RevisionConflict):
                save_story(path, original, expected_revision=revision)

            history = list_history(path)
            self.assertEqual(history[0].history_id, story.backup_dir.name)
            restored = restore_history(
                path,
                history[0].history_id,
                expected_revision=story.revision,
            )
            self.assertEqual(
                json.loads((path / "project_bible.json").read_text(encoding="utf-8"))["project"]["title"],
                "Pilot",
            )
            self.assertNotEqual(restored.revision, story.revision)

    def test_structured_character_and_shot_edits_validate_and_rollback(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            character = {
                "id": "hero",
                "name": "Hero",
                "role": "protagonist",
                "visual_identity": "short silver hair",
                "wardrobe": "blue coat",
                "continuity_notes": "coat remains buttoned",
                "reference_prompt": "neutral character turnaround",
                "consistency_prompt": "preserve face, hair, and coat",
                "reference_assets": [],
            }
            result = save_characters(
                path,
                [character],
                consistency_rules=["Preserve the blue coat."],
                expected_revision=project_revision(path),
            )
            save_shots(
                path,
                [
                    {
                        "shot_number": 1,
                        "duration": "3s",
                        "camera_movement": "slow push",
                        "framing": "wide",
                        "visual_description": "Hero enters a quiet room",
                        "image_prompt": "wide quiet room",
                        "video_prompt": "slow push",
                        "dialogue": "",
                        "narration": "",
                        "music": "soft pulse",
                        "sound_effects": "door",
                        "review_status": "draft",
                    }
                ],
                expected_revision=result.revision,
            )
            self.assertEqual(validate_project(path), [])
            before = (path / "characters.json").read_text(encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "validation"):
                save_characters(
                    path,
                    [{**character, "name": ""}],
                    expected_revision=project_revision(path),
                )
            self.assertEqual((path / "characters.json").read_text(encoding="utf-8"), before)

    def test_planning_validation_error_identifies_editor_row_and_field(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            with self.assertRaises(PlanningValidationError) as raised:
                save_shots(
                    path,
                    [
                        {
                            "shot_number": "1",
                            "duration": "three seconds",
                            "camera_movement": "locked",
                            "framing": "medium",
                            "visual_description": "A test frame",
                            "image_prompt": "frame",
                            "video_prompt": "motion",
                            "dialogue": "",
                            "narration": "",
                            "music": "",
                            "sound_effects": "",
                            "review_status": "draft",
                        }
                    ],
                    expected_revision=project_revision(path),
                )
            issue = raised.exception.issues[0]
            self.assertEqual(issue["editor"], "shots")
            self.assertEqual(issue["row"], 0)
            self.assertEqual(issue["field"], "duration")

    def test_browser_review_services_collect_diff_apply_and_restore(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            request = create_request(path, "adaptation", "Adapt this scene.")
            saved = save_response(
                path,
                request.request_id,
                "# Adaptation\n\nA compact, rights-cleared scene.",
                expected_revision=project_revision(path),
            )
            collected = collect_review_request(
                path,
                request.request_id,
                expected_revision=saved["revision"],
            )
            output_id = collected["output"]["output_id"]
            inspection = inspect_review_output(path, "adaptation", output_id)
            self.assertTrue(inspection["parse_ok"])
            self.assertIn("proposed/adaptation.md", inspection["diff"])

            applied = apply_review_output(
                path,
                "adaptation",
                output_id,
                expected_revision=collected["revision"],
            )
            self.assertIn("rights-cleared", (path / "adaptation.md").read_text(encoding="utf-8"))
            restored = restore_output_backup(
                path,
                applied["backup_id"],
                expected_revision=applied["revision"],
            )
            self.assertIn("To be generated", (path / "adaptation.md").read_text(encoding="utf-8"))
            self.assertNotEqual(restored["revision"], applied["revision"])

    def test_local_dashboard_secures_mutations_and_rejects_stale_revision(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_pilot_project(root)
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"

            def post_next(headers: dict[str, str], revision: str) -> int:
                body = json.dumps(
                    {"mode": "manual_file", "expected_revision": revision}
                ).encode("utf-8")
                request = urllib.request.Request(
                    f"{origin}/api/projects/pilot-scene/next",
                    data=body,
                    headers={"Content-Type": "application/json", **headers},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(request) as response:
                        return response.status
                except HTTPError as exc:
                    return exc.code

            try:
                with urllib.request.urlopen(f"{origin}/api/session") as response:
                    token = json.loads(response.read().decode("utf-8"))["mutation_token"]
                with urllib.request.urlopen(f"{origin}/api/projects/pilot-scene") as response:
                    revision = json.loads(response.read().decode("utf-8"))["revision"]

                self.assertEqual(post_next({}, revision), 403)
                self.assertEqual(
                    post_next(
                        {"X-MythoFrame-Token": token, "Origin": "http://evil.example"},
                        revision,
                    ),
                    403,
                )
                trusted = {"X-MythoFrame-Token": token, "Origin": origin}
                self.assertEqual(post_next(trusted, revision), 201)
                self.assertEqual(post_next(trusted, revision), 409)

                bad_host = urllib.request.Request(
                    f"{origin}/api/health",
                    headers={"Host": "evil.example"},
                )
                with self.assertRaises(HTTPError) as raised:
                    urllib.request.urlopen(bad_host)
                self.assertEqual(raised.exception.code, 403)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_local_dashboard_serves_health_and_static_shell(self) -> None:
        with TemporaryDirectory() as tmp:
            server = create_server(Path(tmp), port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(payload["status"], "ok")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as response:
                    html = response.read().decode("utf-8")
                self.assertIn("MythoFrame", html)
                self.assertIn('id="brief-form"', html)
                self.assertIn('href="/advanced"', html)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_project_media_streams_single_ranges_and_head_without_read_bytes(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            media = project_dir(root, "pilot") / "assets" / "video_clips" / "large.mp4"
            media.parent.mkdir(parents=True, exist_ok=True)
            with media.open("wb") as target:
                target.write(b"0123456789abcdef")
                target.seek(2 * 1024 * 1024)
                target.write(b"Z")
            size = media.stat().st_size
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            url = f"{origin}/api/projects/pilot/media/assets/video_clips/large.mp4"
            try:
                with patch.object(
                    Path,
                    "read_bytes",
                    side_effect=AssertionError("Project media must be streamed."),
                ):
                    request = urllib.request.Request(
                        url,
                        headers={"Range": "bytes=4-9"},
                    )
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.status, 206)
                        self.assertEqual(response.read(), b"456789")
                        self.assertEqual(response.headers["Accept-Ranges"], "bytes")
                        self.assertEqual(
                            response.headers["Content-Range"],
                            f"bytes 4-9/{size}",
                        )

                    request = urllib.request.Request(
                        url,
                        headers={"Range": "bytes=-4"},
                    )
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.read(), b"\x00\x00\x00Z")

                    request = urllib.request.Request(url, method="HEAD")
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), b"")
                        self.assertEqual(int(response.headers["Content-Length"]), size)
                        self.assertEqual(response.headers["Accept-Ranges"], "bytes")

                    request = urllib.request.Request(
                        url,
                        headers={"Range": f"bytes={size}-"},
                    )
                    with self.assertRaises(HTTPError) as raised:
                        urllib.request.urlopen(request)
                    self.assertEqual(raised.exception.code, 416)
                    self.assertEqual(
                        raised.exception.headers["Content-Range"],
                        f"bytes */{size}",
                    )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_job_api_paginates_complete_history_with_total_and_state_counts(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            store = JobStore(root)
            for index in range(205):
                store.create_job(
                    project_slug="pilot",
                    kind="history",
                    provider="fixture",
                    input={"index": index},
                    idempotency_key=f"history-{index:03d}",
                    requires_approval=True,
                )
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                cursor = ""
                job_ids: list[str] = []
                page_sizes: list[int] = []
                while True:
                    suffix = f"&cursor={cursor}" if cursor else ""
                    with urllib.request.urlopen(
                        f"{origin}/api/jobs?project=pilot&limit=100{suffix}"
                    ) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    page_sizes.append(len(payload["jobs"]))
                    job_ids.extend(item["id"] for item in payload["jobs"])
                    self.assertEqual(payload["total"], 205)
                    self.assertEqual(payload["state_counts"], {"awaiting_approval": 205})
                    cursor = str(payload.get("next_cursor") or "")
                    if not cursor:
                        break
                self.assertEqual(page_sizes, [100, 100, 5])
                self.assertEqual(len(job_ids), 205)
                self.assertEqual(len(set(job_ids)), 205)

                with self.assertRaises(HTTPError) as raised:
                    urllib.request.urlopen(
                        f"{origin}/api/jobs?project=pilot&cursor=not-a-valid-cursor"
                    )
                self.assertEqual(raised.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_local_dashboard_packs_downloads_and_imports_project_bundle(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(f"{origin}/api/session") as response:
                    token = json.loads(response.read().decode("utf-8"))["mutation_token"]
                trusted = {"X-MythoFrame-Token": token, "Origin": origin}
                request = urllib.request.Request(
                    f"{origin}/api/projects/pilot/bundle",
                    data=b"{}",
                    headers={"Content-Type": "application/json", **trusted},
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    packed = json.loads(response.read().decode("utf-8"))
                with urllib.request.urlopen(origin + packed["download_url"]) as response:
                    bundle_bytes = response.read()
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertTrue(bundle_bytes.startswith(b"PK"))

                request = urllib.request.Request(
                    f"{origin}/api/bundles/import?slug=pilot-copy",
                    data=bundle_bytes,
                    headers={"Content-Type": "application/zip", **trusted},
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    imported = json.loads(response.read().decode("utf-8"))
                self.assertEqual(imported["project"]["slug"], "pilot-copy")
                self.assertEqual(validate_project(project_dir(root, "pilot-copy")), [])
                staging = root / ".mythoframe" / "staging" / "bundle-imports"
                self.assertEqual(list(staging.iterdir()), [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_upload_staging_checks_signature_size_cleanup_and_disk_full(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            png = b"\x89PNG\r\n\x1a\n" + b"fixture"
            staged = stage_upload(
                root,
                asset_type="storyboard",
                filename="frame.png",
                content_type="image/png",
                declared_length=len(png),
                stream=BytesIO(png),
            )
            self.assertTrue(staged.path.exists())
            with self.assertRaisesRegex(ValueError, "signature"):
                stage_upload(
                    root,
                    asset_type="storyboard",
                    filename="bad.png",
                    content_type="image/png",
                    declared_length=4,
                    stream=BytesIO(b"nope"),
                )
            with self.assertRaisesRegex(ValueError, "25 MB"):
                stage_upload(
                    root,
                    asset_type="storyboard",
                    filename="huge.png",
                    content_type="image/png",
                    declared_length=26 * 1024 * 1024,
                    stream=BytesIO(b""),
                )

            class FullStream:
                def read(self, _size: int) -> bytes:
                    raise OSError(errno.ENOSPC, "disk full")

            with self.assertRaises(StorageFullError):
                stage_upload(
                    root,
                    asset_type="storyboard",
                    filename="full.png",
                    content_type="image/png",
                    declared_length=16,
                    stream=FullStream(),
                )
            removed = cleanup_staging(root, max_age_seconds=0)
            self.assertIn(staged.path, removed)
            self.assertFalse(staged.path.exists())

    def test_local_dashboard_uploads_media_without_browser_filesystem_paths(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(f"{origin}/api/session") as response:
                    token = json.loads(response.read().decode("utf-8"))["mutation_token"]
                with urllib.request.urlopen(f"{origin}/api/projects/pilot") as response:
                    revision = json.loads(response.read().decode("utf-8"))["revision"]
                png = b"\x89PNG\r\n\x1a\n" + b"browser fixture"
                request = urllib.request.Request(
                    f"{origin}/api/projects/pilot/uploads?asset_type=storyboard&filename=frame.png&candidate_id=shot_001_browser&shot=1&provider=test",
                    data=png,
                    headers={
                        "Content-Type": "image/png",
                        "Origin": origin,
                        "X-MythoFrame-Token": token,
                        "X-MythoFrame-Revision": revision,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    imported = json.loads(response.read().decode("utf-8"))
                self.assertEqual(imported["candidate_id"], "shot_001_browser")
                candidate = list_asset_candidates(project_dir(root, "pilot"))[0]
                self.assertEqual(candidate["source_path"], "browser-upload:frame.png")
                staging = root / ".mythoframe" / "staging" / "uploads"
                self.assertEqual(list(staging.glob("*")), [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_event_stream_and_poll_fallback_share_durable_cursor(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            created = JobStore(root).create_job(
                project_slug="pilot",
                kind="fixture_image",
                provider="demo_fixture",
                input={"shot_number": 1},
                idempotency_key="sse-fixture",
                requires_approval=True,
            )
            server = create_server(root, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(
                    f"{origin}/api/events/stream?after=0&project=pilot"
                ) as response:
                    stream = response.read().decode("utf-8")
                    self.assertIn("text/event-stream", response.headers["Content-Type"])
                self.assertIn("event: job_event", stream)
                self.assertIn(created.id, stream)
                events = JobStore(root).list_events(project_slug="pilot")
                cursor = events[-1].id
                with urllib.request.urlopen(
                    f"{origin}/api/events?after=0&project=pilot"
                ) as response:
                    polled = json.loads(response.read().decode("utf-8"))
                self.assertEqual(polled["cursor"], cursor)
                self.assertEqual(polled["events"][-1]["id"], cursor)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_validation_rejects_bad_csv_header(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text("bad,header\n", encoding="utf-8")

            problems = validate_project(path)

            self.assertTrue(any("Unexpected CSV headers" in problem for problem in problems))

    def test_validation_rejects_bad_csv_row_values(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text(
                (
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "one,three seconds,pan,wide,scene,img,vid,,,,,done\n"
                ),
                encoding="utf-8",
            )

            problems = validate_project(path)

            self.assertTrue(any("Expected integer `shot_number`" in problem for problem in problems))
            self.assertTrue(any("Expected duration like" in problem for problem in problems))
            self.assertTrue(any("Invalid `review_status`" in problem for problem in problems))

    def test_validation_rejects_unknown_shot_reference(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text(
                (
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "1,3s,pan,wide,scene,img,vid,,,,,draft\n"
                ),
                encoding="utf-8",
            )
            (path / "image_prompts.csv").write_text(
                (
                    "shot_number,candidate_id,prompt,reference_assets,negative_prompt,status,"
                    "selected_asset\n"
                    "2,shot_002_a,prompt,pending_reference,,draft,\n"
                ),
                encoding="utf-8",
            )

            problems = validate_project(path)

            self.assertTrue(any("Unknown shot_number" in problem for problem in problems))

    def test_asset_path_convention(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "projects" / "pilot"

            self.assertEqual(
                asset_path(project, "storyboard", shot=1).as_posix(),
                (project / "assets" / "storyboards" / "shot_001_img_v001.png").as_posix(),
            )
            self.assertEqual(
                asset_path(
                    project,
                    "storyboard",
                    shot=1,
                    label="exit_keyframe",
                ).as_posix(),
                (
                    project
                    / "assets"
                    / "storyboards"
                    / "shot_001_exit_img_v001.png"
                ).as_posix(),
            )
            self.assertEqual(
                asset_path(project, "voice", shot=2, line=3).as_posix(),
                (
                    project
                    / "assets"
                    / "audio"
                    / "voice"
                    / "shot_002_line_003_v001.wav"
                ).as_posix(),
            )

    def test_pilot_scaffold_writes_original_source_brief(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_pilot_project(root)

            source = (path / "source_brief.md").read_text(encoding="utf-8")
            bible = json.loads((path / "project_bible.json").read_text(encoding="utf-8"))

            self.assertIn("The Last Lantern", source)
            self.assertEqual(bible["project"]["status"], "pilot_seeded")
            self.assertIn("- Runtime: 12-20 seconds", source)
            self.assertEqual(bible["project"]["runtime"], "12-20 seconds")
            self.assertEqual(validate_project(path), [])

    def test_workflow_status_finds_next_stage(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_pilot_project(root)

            statuses = stage_statuses(path)
            next_status = next_stage(path)

            self.assertEqual(statuses[0].stage, "adaptation")
            self.assertEqual(statuses[0].status, "ready")
            self.assertEqual(next_status.stage, "edit_plan")
            self.assertEqual(next_status.status, "draft")

    def test_dialogue_free_sound_plan_is_ready_with_designed_sound(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "sound_plan.csv").write_text(
                (
                    "cue_id,shot_number,cue_type,description,timing,status,audio_asset\n"
                    "ambience,1,ambience,quiet room tone,at 0s,planned,\n"
                ),
                encoding="utf-8",
            )

            sound = next(
                item for item in stage_statuses(path) if item.stage == "sound_plan"
            )
            self.assertEqual(sound.status, "ready")
            self.assertIn("voice_lines.csv: headers only", sound.detail)
            self.assertIn("sound_plan.csv: 1 data row(s)", sound.detail)

    def test_cli_pilot_and_review(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertEqual(main(["--root", tmp, "pilot", "pilot-scene"]), 0)
            self.assertEqual(main(["--root", tmp, "review", "pilot-scene"]), 0)

    def test_apply_markdown_output_updates_script(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            output_dir = path / "outputs" / "script"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text("```markdown\n# Pilot Script\n\nScene text.\n```", encoding="utf-8")

            result = apply_stage_output(path, "script", output)

            self.assertEqual(result.written_files, (path / "script.md",))
            self.assertEqual((path / "script.md").read_text(encoding="utf-8").strip(), "# Pilot Script\n\nScene text.")

    def test_apply_json_output_normalizes_characters(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            output_dir = path / "outputs" / "characters"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text(
                (
                    "```json\n"
                    '{"characters":[{"id":"courier","name":"Courier",'
                    '"reference_prompt":"ref","consistency_prompt":"same"}],'
                    '"consistency_rules":[]}'
                    "\n```"
                ),
                encoding="utf-8",
            )

            apply_stage_output(path, "characters", output)
            data = json.loads((path / "characters.json").read_text(encoding="utf-8"))

            self.assertEqual(data["characters"][0]["id"], "courier")
            self.assertEqual(validate_project(path), [])

    def test_apply_sound_plan_splits_two_csv_blocks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text(
                (
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "1,3s,pan,wide,scene,img,vid,Hello,,soft,wind,draft\n"
                ),
                encoding="utf-8",
            )
            output_dir = path / "outputs" / "sound_plan"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text(
                (
                    "```csv\n"
                    "line_id,shot_number,speaker,text,voice_style,status,audio_asset\n"
                    "1,1,Courier,Hello,warm,draft,assets/audio/voice/shot_001_line_001_v001.wav\n"
                    "```\n\n"
                    "```csv\n"
                    "cue_id,shot_number,cue_type,description,timing,status,audio_asset\n"
                    "wind,1,sfx,Wind through stone,whole shot,draft,assets/audio/sfx/shot_001_wind_v001.wav\n"
                    "```"
                ),
                encoding="utf-8",
            )

            apply_stage_output(path, "sound_plan", output)

            self.assertIn("Courier", (path / "voice_lines.csv").read_text(encoding="utf-8"))
            self.assertIn("Wind through stone", (path / "sound_plan.csv").read_text(encoding="utf-8"))
            self.assertEqual(validate_project(path), [])

    def test_apply_invalid_output_rolls_back(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            original = (path / "characters.json").read_text(encoding="utf-8")
            output_dir = path / "outputs" / "characters"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text('{"characters":"not a list"}', encoding="utf-8")

            with self.assertRaises(ValueError):
                apply_stage_output(path, "characters", output)

            self.assertEqual((path / "characters.json").read_text(encoding="utf-8"), original)

    def test_cli_apply_output_and_draft_edit_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            output_dir = path / "outputs" / "shot_table"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text(
                (
                    "```csv\n"
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "1,3s,pan,wide,scene,img,vid,,,,,draft\n"
                    "```"
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                main(["--root", tmp, "apply-output", "pilot", "shot_table"]),
                0,
            )
            self.assertEqual(main(["--root", tmp, "draft-edit", "pilot"]), 0)
            self.assertEqual(main(["--root", tmp, "export-manifest", "pilot"]), 0)
            manifest = path / "assets" / "exports" / "edit_manifest.txt"

            self.assertTrue(manifest.exists())
            self.assertIn("shot 1", manifest.read_text(encoding="utf-8"))

    def test_pack_unpack_round_trip_includes_ignored_work(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = init_pilot_project(root)
            ignored_output = path / "outputs" / "script" / "raw.md"
            ignored_output.parent.mkdir(parents=True, exist_ok=True)
            ignored_output.write_text("raw output", encoding="utf-8")

            bundle = pack_project(root, "pilot-scene").path
            with zipfile.ZipFile(bundle) as archive:
                self.assertIn("project/outputs/script/raw.md", archive.namelist())
                self.assertNotIn("project/.mythoframe.lock", archive.namelist())

            new_root = root / "other"
            result = unpack_project(new_root, bundle)

            self.assertTrue((result.path / "source_brief.md").exists())
            self.assertEqual((result.path / "outputs" / "script" / "raw.md").read_text(encoding="utf-8"), "raw output")

    def test_bundle_round_trip_imports_only_redacted_archived_project_history(self) -> None:
        with TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"MYTHOFRAME_TEST_SECRET": "never-export-this-secret"},
        ):
            root = Path(tmp)
            path = init_pilot_project(root)
            store = JobStore(root)
            terminal = store.create_job(
                project_slug="pilot-scene",
                kind="external_video",
                provider="real-provider",
                input={"prompt": "Lantern moves", "api_token": "never-export-this-secret"},
                idempotency_key="raw-idempotency-key-must-not-export",
                stage="video",
                shot_number=1,
                model="video-model",
                settings={"aspect_ratio": "16:9", "secret": "never-export-this-secret"},
            )
            leased = store.lease_next("bundle-test")
            self.assertEqual(leased.id, terminal.id)
            store.transition(
                terminal.id,
                "succeeded",
                worker_id="bundle-test",
                event_type="provider_collected",
                output={"path": "assets/video_clips/shot_001_clip_v001.mp4"},
                remote_id="remote-123",
                actual_cost_amount=0.25,
                attempt_metadata={"password": "never-export-this-secret", "codec": "h264"},
            )
            pending = store.create_job(
                project_slug="pilot-scene",
                kind="external_image",
                provider="real-provider",
                input={"prompt": "second candidate"},
                idempotency_key="pilot-pending",
                stage="image",
                shot_number=1,
            )
            store.create_job(
                project_slug="other-project",
                kind="private",
                provider="other-provider",
                input={"password": "other-project-secret"},
                idempotency_key="other-private-key",
            )

            bundle = pack_project(root, "pilot-scene")
            self.assertEqual(bundle.jobs, 2)
            with zipfile.ZipFile(bundle.path) as archive:
                self.assertEqual(json.loads(archive.read("manifest.json"))["bundle_version"], 2)
                ledger_text = archive.read("ledger/project.json").decode("utf-8")
                ledger = json.loads(ledger_text)
            self.assertEqual(len(ledger["jobs"]), 2)
            self.assertNotIn("never-export-this-secret", ledger_text)
            self.assertNotIn("raw-idempotency-key-must-not-export", ledger_text)
            self.assertNotIn("other-project-secret", ledger_text)
            self.assertNotIn("other-project", ledger_text)
            self.assertNotIn("approval_token_hash", ledger_text)
            self.assertNotIn("lease_owner", ledger_text)

            new_root = root / "portable"
            unpacked = unpack_project(new_root, bundle.path, slug="pilot-copy")
            self.assertEqual(unpacked.jobs, 2)
            self.assertTrue((unpacked.path / "source_brief.md").exists())
            imported_store = JobStore(new_root)
            imported = imported_store.list_jobs(project_slug="pilot-copy")
            self.assertEqual(len(imported), 2)
            self.assertTrue(all(job.archived for job in imported))
            imported_terminal = next(job for job in imported if job.source_job_id == terminal.id)
            imported_pending = next(job for job in imported if job.source_job_id == pending.id)
            self.assertEqual(imported_terminal.state, "succeeded")
            self.assertEqual(imported_terminal.remote_id, "remote-123")
            self.assertEqual(imported_pending.state, "interrupted")
            self.assertIsNone(imported_store.lease_next("must-not-run"))
            self.assertIsNone(imported_store.lease_next_external("must-not-poll"))
            with self.assertRaisesRegex(InvalidJobTransition, "archived"):
                imported_store.retry_job(imported_pending.id)
            self.assertEqual(
                imported_store.list_attempts(imported_terminal.id)[0].metadata["codec"],
                "h264",
            )
            self.assertEqual(
                imported_store.list_events(job_id=imported_terminal.id)[-1].event_type,
                "bundle_imported",
            )

    def test_output_inspect_and_repair(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            output_dir = path / "outputs" / "characters"
            output_dir.mkdir(parents=True, exist_ok=True)
            output = output_dir / "001.md"
            output.write_text(
                (
                    "Here is the JSON:\n"
                    "```json\n"
                    '{"characters":[{"id":"hero","name":"Hero",'
                    '"reference_prompt":"ref","consistency_prompt":"same"}],'
                    '"consistency_rules":[]}'
                    "\n```"
                ),
                encoding="utf-8",
            )

            inspection = inspect_stage_output(path, "characters", output)
            repaired = repair_stage_output(path, "characters", output)

            self.assertTrue(inspection.parse_ok)
            self.assertIn("Parsed artifacts", inspection.messages[0])
            self.assertIn("characters.json", repaired.read_text(encoding="utf-8"))

    def test_subtitle_export_from_voice_lines(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text(
                (
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "1,2.5s,pan,wide,scene,img,vid,Hello,,soft,wind,draft\n"
                ),
                encoding="utf-8",
            )
            (path / "voice_lines.csv").write_text(
                (
                    "line_id,shot_number,speaker,text,voice_style,status,audio_asset\n"
                    "1,1,Courier,Hello there,warm,draft,\n"
                ),
                encoding="utf-8",
            )

            srt = export_subtitles(path, fmt="srt")
            vtt = export_subtitles(path, fmt="vtt")

            self.assertIn("00:00:00,000 --> 00:00:02,500", srt.read_text(encoding="utf-8"))
            self.assertTrue(vtt.read_text(encoding="utf-8").startswith("WEBVTT"))

    def test_rough_cut_requires_ffmpeg(self) -> None:
        # Patch the renderer's complete discovery boundary.  Mocking only PATH
        # lookup is insufficient because production also supports an explicit
        # MYTHOFRAME_FFMPEG path and a workspace-local .tools installation.
        with patch("mythoframe.renderer.find_ffmpeg", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg"):
                render_rough_cut(Path("unused"))

    def test_rough_cut_reports_missing_assets_before_rendering(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "edit_plan.json").write_text(
                json.dumps({"clips": [{"video_asset": "assets/video_clips/missing.mp4"}]}),
                encoding="utf-8",
            )

            with patch("mythoframe.renderer.shutil.which", return_value="ffmpeg"):
                with self.assertRaisesRegex(FileNotFoundError, "Missing video assets"):
                    render_rough_cut(path)

    def test_import_and_select_storyboard_asset_updates_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "shot_table.csv").write_text(
                (
                    "shot_number,duration,camera_movement,framing,visual_description,"
                    "image_prompt,video_prompt,dialogue,narration,music,sound_effects,"
                    "review_status\n"
                    "1,3s,pan,wide,scene,img,vid,,,,,draft\n"
                ),
                encoding="utf-8",
            )
            (path / "image_prompts.csv").write_text(
                (
                    "shot_number,candidate_id,prompt,reference_assets,negative_prompt,status,"
                    "selected_asset\n"
                    "1,shot_001_a,prompt,assets/references/hero.png,,generated,\n"
                ),
                encoding="utf-8",
            )
            (path / "video_prompts.csv").write_text(
                (
                    "shot_number,source_image,prompt,duration,status,selected_clip\n"
                    "1,assets/storyboards/stale.png,move,3s,pending,\n"
                ),
                encoding="utf-8",
            )
            source = root / "generated.png"
            source.write_text("fake image", encoding="utf-8")

            imported = import_asset(
                path,
                source,
                "storyboard",
                candidate_id="shot_001_a",
                shot=1,
                provider="TestSite",
                request_id="req-1",
            )
            selected = set_asset_status(path, "shot_001_a", status="selected")

            self.assertTrue(imported.destination.exists())
            self.assertIn(path / "image_prompts.csv", selected.updated_files)
            self.assertIn(path / "video_prompts.csv", selected.updated_files)
            rows = (path / "image_prompts.csv").read_text(encoding="utf-8")
            self.assertIn("assets/storyboards/shot_001_img_v001.png", rows)
            video_rows = (path / "video_prompts.csv").read_text(encoding="utf-8")
            self.assertIn("assets/storyboards/shot_001_img_v001.png", video_rows)
            self.assertNotIn("assets/storyboards/stale.png", video_rows)
            candidates = list_asset_candidates(path)
            self.assertEqual(candidates[0]["provider"], "TestSite")
            self.assertEqual(candidates[0]["status"], "selected")
            self.assertEqual(missing_media(path), [])
            self.assertEqual(validate_project(path), [])

    def test_asset_import_rejects_symlinked_destination_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            project = project_dir(root, "pilot")
            outside = root / "outside-video-assets"
            outside.mkdir()
            destination_root = project / "assets" / "video_clips"
            destination_root.parent.mkdir(parents=True, exist_ok=True)
            try:
                destination_root.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("Directory symlink creation is unavailable on this host.")
            source = root / "provider.mp4"
            source.write_bytes(b"provider-video")

            with self.assertRaisesRegex(ValueError, "symbolic links|outside the project"):
                import_asset(
                    project,
                    source,
                    "video_clip",
                    candidate_id="clip-symlink-escape",
                    shot=1,
                )
            self.assertEqual(list(outside.iterdir()), [])

    def test_repeated_asset_import_allocates_versions_and_preserves_provenance_in_bundle(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            png_header = (
                b"\x89PNG\r\n\x1a\n"
                + b"\x00\x00\x00\rIHDR"
                + (1024).to_bytes(4, "big")
                + (576).to_bytes(4, "big")
            )
            first_source = root / "candidate-a.png"
            second_source = root / "candidate-b.png"
            first_source.write_bytes(png_header + b"first")
            second_source.write_bytes(png_header + b"second")

            first = import_asset(
                path,
                first_source,
                "storyboard",
                candidate_id="shot_001_a",
                shot=1,
                version=None,
                provider="ChatGPT Images",
                model="gpt-image-2",
                settings={"quality": "medium", "api_key": "must-redact"},
                job_id="job-image-1",
                request_id="request-a",
                remote_id="remote-a",
                attempt_number=1,
                input_hash="prompt-hash",
                import_method="browser_upload",
                original_filename="download-a.png",
                mime_type="image/png",
            )
            second = import_asset(
                path,
                second_source,
                "storyboard",
                candidate_id="shot_001_b",
                shot=1,
                version=None,
                provider="ChatGPT Images",
                model="gpt-image-2",
            )
            set_asset_status(path, second.candidate_id, status="selected", notes="Best framing")

            self.assertEqual((first.version, second.version), (1, 2))
            self.assertTrue(first.destination.name.endswith("_v001.png"))
            self.assertTrue(second.destination.name.endswith("_v002.png"))
            candidates = list_asset_candidates(path)
            provenance = candidates[0]["provenance"]
            self.assertEqual(provenance["model"], "gpt-image-2")
            self.assertEqual(provenance["settings"]["api_key"], "[redacted]")
            self.assertEqual(provenance["job_id"], "job-image-1")
            self.assertEqual(candidates[0]["media"]["sha256"], hashlib.sha256(first_source.read_bytes()).hexdigest())
            self.assertEqual(candidates[0]["media"]["width"], 1024)

            bundle = pack_project(root, "pilot")
            portable = root / "portable"
            unpacked = unpack_project(portable, bundle.path, slug="pilot-copy")
            restored = list_asset_candidates(unpacked.path)
            self.assertEqual([item["version"] for item in restored], [1, 2])
            self.assertEqual(restored[0]["provenance"]["request_id"], "request-a")
            self.assertEqual(restored[1]["status"], "selected")

    def test_select_video_asset_updates_prompt_and_edit_plan(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "video_prompts.csv").write_text(
                (
                    "shot_number,source_image,prompt,duration,status,selected_clip\n"
                    "1,assets/storyboards/shot_001_img_v001.png,move,3s,generated,\n"
                ),
                encoding="utf-8",
            )
            (path / "edit_plan.json").write_text(
                json.dumps(
                    {
                        "timeline": {"aspect_ratio": "16:9", "runtime": "3s", "frame_rate": "24fps"},
                        "clips": [
                            {
                                "shot_number": 1,
                                "video_asset": "assets/video_clips/placeholder.mp4",
                                "start": "00:00:00.000",
                                "duration": "3s",
                            }
                        ],
                        "audio": {"dialogue": [], "narration": [], "music": [], "sound_effects": []},
                        "subtitles": [],
                        "review_gates": [],
                    }
                ),
                encoding="utf-8",
            )
            source = root / "clip.mp4"
            source.write_text("fake video", encoding="utf-8")

            import_asset(path, source, "video_clip", candidate_id="clip_a", shot=1)
            selected = set_asset_status(path, "clip_a", status="selected")

            self.assertIn(path / "video_prompts.csv", selected.updated_files)
            self.assertIn(path / "edit_plan.json", selected.updated_files)
            self.assertIn(
                "assets/video_clips/shot_001_clip_v001.mp4",
                (path / "video_prompts.csv").read_text(encoding="utf-8"),
            )
            edit_plan = json.loads((path / "edit_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(
                edit_plan["clips"][0]["video_asset"],
                "assets/video_clips/shot_001_clip_v001.mp4",
            )

    def test_missing_media_reports_selected_paths(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            (path / "image_prompts.csv").write_text(
                (
                    "shot_number,candidate_id,prompt,reference_assets,negative_prompt,status,"
                    "selected_asset\n"
                    "1,shot_001_a,prompt,,,selected,assets/storyboards/missing.png\n"
                ),
                encoding="utf-8",
            )

            missing = missing_media(path)

            self.assertEqual(len(missing), 1)
            self.assertIn("missing.png", missing[0].path.name)
            self.assertEqual(main(["--root", tmp, "missing-media", "pilot"]), 1)

    def test_request_dashboard_reads_completed_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            record = create_request(
                path,
                "script",
                "Write.",
                mode="codex_web",
                metadata={"target_site": "ChatGPT", "target_model": "gpt-4.1-mini"},
            )
            record.response_path.write_text(
                f"Header\n{OUTPUT_MARKER}\nDone.",
                encoding="utf-8",
            )
            collect_response(path, record.request_id)

            completed = list_completed(path)

            self.assertEqual(completed[0].mode, "codex_web")
            self.assertEqual(completed[0].target_site, "ChatGPT")
            self.assertEqual(completed[0].target_model, "gpt-4.1-mini")
            self.assertEqual(main(["--root", tmp, "requests", "pilot", "--completed"]), 0)

    def test_doctor_reports_no_failures_for_valid_project_without_openai_smoke(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="pilot", title="Pilot"))
            path = project_dir(root, "pilot")
            repo_root = Path(__file__).resolve().parents[1]

            checks = run_doctor(repo_root, path)

            self.assertFalse(has_failures(checks))

    def test_doctor_finds_workspace_bundled_ffmpeg(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "prompts").mkdir()
            (root / "pyproject.toml").write_text(
                "[project]\nname='doctor-test'\n",
                encoding="utf-8",
            )
            executable = root / ".tools" / "ffmpeg-test" / "bin" / "ffmpeg.exe"
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fixture")

            with patch("mythoframe.renderer.shutil.which", return_value=None), patch.dict(
                os.environ,
                {"MYTHOFRAME_FFMPEG": ""},
            ):
                checks = run_doctor(root)

            ffmpeg = next(check for check in checks if check.name == "ffmpeg")
            self.assertEqual(ffmpeg.status, "ok")
            self.assertEqual(Path(ffmpeg.detail), executable)

    def test_cli_guides_are_available(self) -> None:
        self.assertEqual(main(["guide", "pilot-scene"]), 0)
        self.assertEqual(main(["providers"]), 0)

    def test_cli_next_creates_request_for_next_stage(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(__file__).resolve().parents[1]
            root = Path(tmp)
            shutil.copytree(repo_root / "prompts", root / "prompts")
            init_pilot_project(root)

            self.assertEqual(main(["--root", tmp, "next", "pilot-scene"]), 0)

            pending = project_dir(root, "pilot-scene") / "requests" / "pending"
            request_files = list(pending.glob("*.request.md"))
            self.assertEqual(len(request_files), 1)
            request_text = request_files[0].read_text(encoding="utf-8")
            self.assertIn("- Stage: edit_plan", request_text)
            self.assertIn("- Provider Profile: seedance-first", request_text)
            self.assertIn("- Target Site: Local ffmpeg after Seedance downloads", request_text)

    def test_cli_pack_unpack_and_subtitles(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertEqual(main(["--root", tmp, "pilot", "pilot-scene"]), 0)
            self.assertEqual(main(["--root", tmp, "pack", "pilot-scene"]), 0)
            bundles = list((Path(tmp) / "bundles").glob("*.mythoframe.zip"))
            self.assertEqual(len(bundles), 1)

            unpack_root = Path(tmp) / "unpacked"
            self.assertEqual(
                main(["--root", str(unpack_root), "unpack", str(bundles[0])]),
                0,
            )
            self.assertTrue((unpack_root / "projects" / "pilot-scene").exists())
