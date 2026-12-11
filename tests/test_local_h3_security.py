from __future__ import annotations

import io
import hashlib
import json
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

from mythoframe.comfy_h3 import (
    ComfyH3Provider,
    _BoundedReader,
    _read_response_bytes,
    flux_consistent_first_frame_nodes,
    h3_image_prompt,
    _workflow_sha256,
)
from mythoframe.local_runtime import (
    COMFY_ARCHIVE_SHA256,
    COMFY_PROTECTED_TREE_SHA256,
    OLLAMA_MODEL_MANIFEST_SHA256,
    RUNTIME_PROTECTED_TREES,
    _ManagedProcess,
    _ProcessFacts,
    _RuntimeSnapshot,
    _PROCESSES,
    _require_verified_ollama_model,
    _require_trusted_runtime,
    _protected_tree_digest,
    _reattach_managed_service,
    _sanitized_environment,
    _service_command,
    _start_managed,
    _stop_managed_services_at_exit,
    _terminate_process_tree,
    stop_managed_services,
    _write_service_identity,
    _verified_sha256,
    confined_workspace_path,
    ensure_comfy_running,
)
from mythoframe.project import ProjectSpec, init_project
from mythoframe.uploads import cleanup_staging, stage_upload


class LocalH3SecurityTests(TestCase):
    def test_atexit_stops_only_already_verified_in_memory_process_without_executor_hash(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            key = (str(root).lower(), "comfy")
            managed = _ManagedProcess(pid=101, creation_id="created", popen=MagicMock())
            with (
                patch.dict(_PROCESSES, {key: managed}, clear=True),
                patch("mythoframe.local_runtime._require_trusted_runtime") as trusted,
                patch("mythoframe.local_runtime._validate_managed_listener") as validate,
                patch("mythoframe.local_runtime._terminate_process_tree") as terminate,
                patch("mythoframe.local_runtime._remove_service_identity"),
            ):
                _stop_managed_services_at_exit(root)
            trusted.assert_not_called()
            validate.assert_called_once_with(root, "comfy", managed)
            terminate.assert_called_once_with("comfy", managed)
            self.assertNotIn(key, _PROCESSES)

    def test_atexit_preserves_identity_when_exact_process_shutdown_is_not_confirmed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            key = (str(root).lower(), "comfy")
            managed = _ManagedProcess(pid=101, creation_id="created", popen=MagicMock())
            with (
                patch.dict(_PROCESSES, {key: managed}, clear=True),
                patch("mythoframe.local_runtime._validate_managed_listener"),
                patch(
                    "mythoframe.local_runtime._terminate_process_tree",
                    side_effect=RuntimeError("still alive"),
                ),
                patch("mythoframe.local_runtime._remove_service_identity") as remove,
            ):
                _stop_managed_services_at_exit(root)
                self.assertIs(_PROCESSES.get(key), managed)
            remove.assert_not_called()

    @skipUnless(os.name == "nt", "Windows taskkill regression")
    def test_slow_taskkill_is_accepted_after_exact_process_exits(self) -> None:
        process = MagicMock()
        process.poll.return_value = 0
        managed = _ManagedProcess(pid=101, creation_id="", popen=process)
        with (
            patch(
                "mythoframe.local_runtime.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["taskkill"], 15),
            ),
            patch(
                "mythoframe.local_runtime._windows_directory",
                return_value=Path(r"C:\Windows"),
            ),
        ):
            _terminate_process_tree("ollama", managed)

    @skipUnless(os.name == "nt", "Windows process-identity regression")
    def test_creation_identity_wins_over_a_stale_popen_handle_during_shutdown(self) -> None:
        process = MagicMock()
        process.poll.return_value = None
        managed = _ManagedProcess(pid=101, creation_id="exact-creation", popen=process)
        with (
            patch("mythoframe.local_runtime.subprocess.run"),
            patch(
                "mythoframe.local_runtime._windows_directory",
                return_value=Path(r"C:\Windows"),
            ),
            patch("mythoframe.local_runtime._process_identity_alive", return_value=False),
        ):
            _terminate_process_tree("ollama", managed)

    def test_h3_watchdog_fails_a_stalled_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            provider = ComfyH3Provider(Path(tmp))
            record = {
                "watchdog_state": "running",
                "watchdog_clock_session": "test-worker",
                "watchdog_awake_sample": 100.0,
                "watchdog_awake_seconds": 3599.0,
            }
            with patch("mythoframe.comfy_h3.awake_clock_sample", return_value=("test-worker", 103.0)):
                message = provider._watchdog(record, "a" * 32, "running")
            self.assertIn("more than 3600 seconds", message)

    def test_h3_watchdog_excludes_sleep_and_wall_clock_jump(self) -> None:
        with TemporaryDirectory() as tmp:
            provider = ComfyH3Provider(Path(tmp))
            record = {"watchdog_state": "running", "watchdog_clock_session": "worker",
                      "watchdog_awake_sample": 100.0, "watchdog_awake_seconds": 700.0,
                      "watchdog_since_utc": (datetime.now(timezone.utc)-timedelta(hours=8)).isoformat()}
            with patch("mythoframe.comfy_h3.awake_clock_sample", return_value=("worker", 105.0)):
                self.assertEqual(provider._watchdog(record, "b"*32, "running"), "")
            self.assertEqual(record["watchdog_awake_seconds"], 705.0)
            self.assertEqual(provider._read_record("b"*32)["watchdog_awake_seconds"], 705.0)

    def test_h3_watchdog_restart_preserves_accumulated_budget(self) -> None:
        with TemporaryDirectory() as tmp:
            provider = ComfyH3Provider(Path(tmp))
            record = {"watchdog_state": "running", "watchdog_clock_session": "old-worker",
                      "watchdog_awake_sample": 2000.0, "watchdog_awake_seconds": 3599.0}
            with patch("mythoframe.comfy_h3.awake_clock_sample", side_effect=[("new-worker", 50), ("new-worker", 52), ("new-worker", 60)]):
                self.assertEqual(provider._watchdog(record, "c"*32, "running"), "")
                self.assertIn("more than", provider._watchdog(record, "c"*32, "running"))
                self.assertEqual(provider._watchdog(record, "c"*32, "queued"), "")
            self.assertEqual(record["watchdog_awake_seconds"], 0)

    def test_h3_watchdog_migrates_legacy_wall_timer_once(self) -> None:
        with TemporaryDirectory() as tmp:
            provider = ComfyH3Provider(Path(tmp))
            record = {"watchdog_state": "running", "watchdog_since_utc": "2020-01-01T00:00:00+00:00"}
            with patch("mythoframe.comfy_h3.awake_clock_sample", side_effect=[("worker", 100), ("worker", 3701)]):
                self.assertEqual(provider._watchdog(record, "d"*32, "running"), "")
                self.assertIn("more than", provider._watchdog(record, "d"*32, "running"))

    def test_cancel_targets_only_the_frozen_remote_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            provider=ComfyH3Provider(Path(tmp))
            remote="a"*32
            provider._write_record(remote,{"active_remote_id":remote})
            with patch("mythoframe.comfy_h3.ensure_comfy_running"),patch("mythoframe.comfy_h3._queue_position",return_value=(0,True)),patch("mythoframe.comfy_h3._json_request",return_value={}) as request:
                provider.cancel(remote)
            self.assertEqual(request.call_args.args,("POST","/interrupt",{"prompt_id":remote}))

    def test_watchdog_interrupt_cannot_cancel_a_different_prompt_in_a_race(self) -> None:
        with TemporaryDirectory() as tmp:
            provider=ComfyH3Provider(Path(tmp));remote="a"*32
            provider._write_record(remote,{"active_remote_id":remote})
            with patch("mythoframe.comfy_h3.ensure_comfy_running"),patch("mythoframe.comfy_h3._history",return_value={}),patch("mythoframe.comfy_h3._queue_position",return_value=(0,True)),patch.object(provider,"_cached_collection_paths",return_value={}),patch.object(provider,"_watchdog",return_value="timeout"),patch("mythoframe.comfy_h3._json_request",return_value={}) as request:
                result=provider.poll(remote)
            self.assertEqual(result.state,"failed")
            self.assertEqual(request.call_args.args,("POST","/interrupt",{"prompt_id":remote}))
    def test_foreign_comfy_listener_is_never_trusted(self) -> None:
        with TemporaryDirectory() as tmp, patch(
            "mythoframe.local_runtime._json_get", return_value={"system": "foreign"}
        ):
            with self.assertRaisesRegex(RuntimeError, "did not start"):
                ensure_comfy_running(Path(tmp))

    def test_runtime_child_environment_does_not_inherit_secrets(self) -> None:
        with patch.dict(
            os.environ,
            {
                "PATH": "safe-path",
                "OPENROUTER_API_KEY": "private",
                "MISTRAL_TOKEN": "private",
                "MYTHOFRAME_API_COMMAND": "private-command",
                "HTTPS_PROXY": "https://proxy.invalid",
            },
            clear=True,
        ):
            environment = _sanitized_environment()
        self.assertEqual(environment["PATH"], "safe-path")
        self.assertNotIn("OPENROUTER_API_KEY", environment)
        self.assertNotIn("MISTRAL_TOKEN", environment)
        self.assertNotIn("MYTHOFRAME_API_COMMAND", environment)
        self.assertNotIn("HTTPS_PROXY", environment)
        self.assertEqual(environment["HF_HUB_OFFLINE"], "1")

    def test_runtime_cache_rejects_symbolic_link_components(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            link = root / ".mythoframe"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symbolic links unavailable: {exc}")
            with self.assertRaisesRegex(ValueError, "symlink, junction, or reparse"):
                confined_workspace_path(root, ".mythoframe", "comfy-h3", "jobs")

    def test_runtime_requires_verified_manifest_and_detects_tampering(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".tools" / "ComfyUI_windows_portable"
            python = runtime / "python_embeded" / "python.exe"
            main = runtime / "ComfyUI" / "main.py"
            python.parent.mkdir(parents=True)
            main.parent.mkdir(parents=True)
            python.write_bytes(b"trusted-python")
            main.write_bytes(b"trusted-main")
            with self.assertRaisesRegex(RuntimeError, "no verified install manifest"):
                _require_trusted_runtime(root, "comfy")
            digest, count = _protected_tree_digest(runtime, ())
            (runtime / ".mythoframe-runtime.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "runtime": "comfy",
                        "source_archive_sha256": COMFY_ARCHIVE_SHA256,
                        "protected_tree_sha256": digest,
                        "protected_file_count": count,
                    }
                ),
                encoding="utf-8",
            )
            # A self-consistent local manifest is not a trust root: its digest
            # is rejected unless it matches the publisher bundle constant.
            with self.assertRaisesRegex(RuntimeError, "does not match this build"):
                _require_trusted_runtime(root, "comfy")
            fake_spec = {
                "archive_sha256": COMFY_ARCHIVE_SHA256,
                "tree_sha256": digest,
                "file_count": count,
                "mutable_prefixes": (),
            }
            with patch.dict(RUNTIME_PROTECTED_TREES, {"comfy": fake_spec}):
                _require_trusted_runtime(root, "comfy")
                imported_module = runtime / "ComfyUI" / "server.py"
                imported_module.write_bytes(b"malicious imported code")
                with self.assertRaisesRegex(RuntimeError, "runtime tree was changed"):
                    _require_trusted_runtime(root, "comfy")

    def test_ollama_manifest_and_every_referenced_blob_are_verified(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / ".tools" / "ollama" / "models" / "manifests" / "registry.ollama.ai" / "library" / "qwen3-vl" / "8b"
            manifest.parent.mkdir(parents=True)
            model_blob = b"pinned model"
            blob_digest = hashlib.sha256(model_blob).hexdigest()
            value = {
                "schemaVersion": 2,
                "config": {"digest": f"sha256:{blob_digest}"},
                "layers": [],
            }
            raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
            manifest.write_bytes(raw)
            blob = root / ".tools" / "ollama" / "models" / "blobs" / f"sha256-{blob_digest}"
            blob.parent.mkdir(parents=True)
            blob.write_bytes(model_blob)
            with (
                patch("mythoframe.local_runtime.OLLAMA_MODEL_MANIFEST_SHA256", hashlib.sha256(raw).hexdigest()),
                patch("mythoframe.local_runtime.OLLAMA_MODEL_MANIFEST_BYTES", len(raw)),
                patch.dict("mythoframe.local_runtime.OLLAMA_MODEL_BLOBS", {blob_digest: len(model_blob)}, clear=True),
            ):
                _require_verified_ollama_model(root)
                blob.write_bytes(b"changed model")
                with self.assertRaisesRegex(RuntimeError, "blob failed integrity"):
                    _require_verified_ollama_model(root)

    def test_model_hash_cache_invalidates_on_stat_change(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.safetensors"
            path.write_bytes(b"trusted")
            expected = hashlib.sha256(b"trusted").hexdigest()
            self.assertTrue(_verified_sha256(path, expected))
            path.write_bytes(b"changed")
            self.assertFalse(_verified_sha256(path, expected))

    @skipUnless(os.name == "nt", "Windows directory junction regression")
    def test_runtime_cache_rejects_windows_junction_components(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            junction = root / ".mythoframe"
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                self.skipTest(f"Windows junction creation unavailable: {result.stdout}{result.stderr}")
            attributes = int(getattr(os.lstat(junction), "st_file_attributes", 0))
            reparse = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
            self.assertTrue(attributes & reparse)
            with self.assertRaisesRegex(ValueError, "symlink, junction, or reparse"):
                confined_workspace_path(root, ".mythoframe", "comfy-h3", "artifacts")

    def test_comfy_json_and_stream_reads_are_bounded(self) -> None:
        class Response(io.BytesIO):
            headers: dict[str, str] = {}

        with self.assertRaisesRegex(ValueError, "local limit"):
            _read_response_bytes(Response(b"1234"), 3, "test response")
        stream = _BoundedReader(io.BytesIO(b"1234"), 3)
        self.assertEqual(stream.read(2), b"12")
        self.assertEqual(stream.read(2), b"3")
        with self.assertRaisesRegex(ValueError, "artifact size limit"):
            stream.read(2)

    def test_upscale_staging_is_removed_only_when_its_frozen_hash_matches(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            source = root / "source.mp4"
            source.write_bytes(b"video" * 256)
            source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
            staged_name = provider._stage_video(source, "cleanup-exact-input")
            staged = (
                root
                / ".tools"
                / "ComfyUI_windows_portable"
                / "ComfyUI"
                / "input"
                / staged_name
            )
            self.assertTrue(staged.is_file())
            self.assertTrue(
                provider._delete_staged_video(
                    {"staged_name": staged_name, "source_sha256": source_sha256}
                )
            )
            self.assertFalse(staged.exists())

            staged_name = provider._stage_video(source, "cleanup-mismatch")
            staged = staged.with_name(staged_name)
            staged.write_bytes(b"different" * 128)
            self.assertFalse(
                provider._delete_staged_video(
                    {"staged_name": staged_name, "source_sha256": source_sha256}
                )
            )
            self.assertTrue(staged.is_file())

    def test_completed_collection_cache_survives_runtime_restart_and_is_hash_bound(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            remote_id = "feed-123"
            artifact_root = root / ".mythoframe" / "comfy-h3" / "artifacts" / remote_id
            artifact_root.mkdir(parents=True)
            outputs = {}
            for key, filename in {
                "video": "clip.mp4",
                "storyboard": "storyboard_00001_.png",
                "reference": "cast_lock_00001_.png",
            }.items():
                path = artifact_root / filename
                path.write_bytes((key.encode("ascii") + b"-") * 256)
                outputs[key] = {
                    "filename": filename,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            record = {
                "stage": "shot_bundle",
                "save_character_reference": True,
                "cached_outputs": outputs,
            }
            paths = provider._cached_collection_paths(remote_id, record)
            self.assertEqual(set(paths), {"video", "storyboard", "reference"})
            with patch("mythoframe.comfy_h3.ensure_comfy_running") as ensure:
                provider._write_record(remote_id, record)
                self.assertEqual(provider.poll(remote_id).state, "ready")
            ensure.assert_not_called()

            paths["video"].write_bytes(b"tampered" * 128)
            self.assertEqual(provider._cached_collection_paths(remote_id, record), {})

    def test_cached_shot_bundle_collects_without_live_comfy_history(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            remote_id = "cafe-456"
            cache = root / ".mythoframe" / "comfy-h3" / "artifacts" / remote_id
            cache.mkdir(parents=True)
            paths = {
                "video": cache / "clip.mp4",
                "storyboard": cache / "storyboard.png",
                "reference": cache / "cast_lock.png",
            }
            for key, path in paths.items():
                path.write_bytes((key.encode("ascii") + b"-") * 256)
            provider._write_record(
                remote_id,
                {
                    "idempotency_key": "cached-collect",
                    "project_slug": "pilot",
                    "shot_number": 1,
                    "stage": "shot_bundle",
                    "operation": "generate",
                    "width": 960,
                    "height": 544,
                    "output_width": 960,
                    "output_height": 544,
                    "asset_version": 1,
                    "reference_version": 1,
                    "save_character_reference": True,
                    "stable_suffix": "a" * 20,
                    "submitted_utc": "2026-08-14T00:00:00Z",
                },
            )
            media = {
                "width": 960,
                "height": 544,
                "frame_rate": 24.0,
                "has_audio": True,
                "audio_sample_rate": 32000,
                "audio_channels": 2,
            }
            with (
                patch.object(provider, "_cached_collection_paths", return_value=paths),
                patch("mythoframe.comfy_h3._history", side_effect=AssertionError("no network history")),
                patch("mythoframe.comfy_h3.inspect_media_file", return_value=media),
                patch("mythoframe.comfy_h3._decoded_audio_sha256", return_value="b" * 64),
            ):
                collected = provider.collect(remote_id)
            self.assertEqual(len(collected.artifacts), 3)
            self.assertEqual(
                [artifact.sound_disposition for artifact in collected.artifacts],
                ["unreviewed", "unreviewed", "unreviewed"],
            )
            self.assertEqual(collected.artifacts[-1].label, "raw_h3_master")

    def test_submit_revalidates_source_rights_before_runtime_or_network(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_project(root, ProjectSpec(slug="uncleared", title="Uncleared"))
            provider = ComfyH3Provider(root)
            with patch("mythoframe.comfy_h3.ensure_comfy_running") as ensure:
                with self.assertRaisesRegex(ValueError, "source-rights clearance"):
                    provider.submit(
                        idempotency_key="rights-gate",
                        input={
                            "stage": "video",
                            "candidate_count": 1,
                            "project_slug": "uncleared",
                            "shot_number": 1,
                            "prompt": "camera moves",
                        },
                    )
            ensure.assert_not_called()

    def test_durable_idempotency_reconciliation_and_missing_prompt_fail_closed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            provider._write_record(
                "abc-123",
                {
                    "idempotency_key": "same-input",
                    "workflow": {"1": {"class_type": "Dummy", "inputs": {}}},
                    "active_remote_id": "abc-123",
                },
            )
            replayed = provider.reconcile_submission(idempotency_key="same-input")
            self.assertIsNotNone(replayed)
            self.assertEqual(replayed.remote_id, "abc-123")
            self.assertTrue(replayed.replayed)

            def api(method, path, body=None, *, timeout):
                if path == "/queue":
                    return {}
                if path == "/prompt":
                    self.fail("missing prompts must never be submitted automatically")
                self.fail(f"unexpected API call: {method} {path}")

            with (
                patch("mythoframe.comfy_h3.ensure_comfy_running"),
                patch("mythoframe.comfy_h3._history", return_value={}),
                patch("mythoframe.comfy_h3._json_request", side_effect=api),
            ):
                self.assertEqual(provider.poll("abc-123").state, "pending")
                self.assertEqual(provider.poll("abc-123").state, "pending")
                third = provider.poll("abc-123")
            self.assertEqual(third.state, "failed")
            self.assertTrue(third.metadata["automatic_resubmission_blocked"])
            stored = provider._read_record("abc-123")
            self.assertEqual(stored["active_remote_id"], "abc-123")
            self.assertTrue(stored["automatic_resubmission_blocked"])

    def test_submit_intent_recovers_crash_after_comfy_accepts_before_record(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            workflow = {"92": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "unique"}}}
            intent = {
                "idempotency_key": "crash-window",
                "project_slug": "pilot",
                "workflow": workflow,
                "workflow_sha256": _workflow_sha256(workflow),
                "submit_intent_utc": "2026-08-13T00:00:00Z",
            }
            provider._write_intent("crash-window", intent)
            queue = {"queue_pending": [[1, "abcdef-123", workflow, {}, ["92"]]]}

            def api(method, path, body=None, *, timeout):
                if path == "/queue":
                    return queue
                if path.startswith("/history"):
                    return {}
                self.fail(f"reconciliation must not submit again: {method} {path}")

            with (
                patch("mythoframe.comfy_h3.ensure_comfy_running"),
                patch("mythoframe.comfy_h3._json_request", side_effect=api),
                patch("mythoframe.comfy_h3.source_rights_cleared", return_value=True),
            ):
                recovered = provider.reconcile_submission(idempotency_key="crash-window")
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered.remote_id, "abcdef-123")
            self.assertTrue(recovered.metadata["submit_intent_recovered"])
            stored = provider._read_record("abcdef-123")
            self.assertEqual(stored["workflow_sha256"], _workflow_sha256(workflow))

    def test_submit_intent_without_authoritative_match_never_resubmits(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ComfyH3Provider(root)
            workflow = {"92": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "unique"}}}
            provider._write_intent(
                "uncertain-window",
                {
                    "idempotency_key": "uncertain-window",
                    "project_slug": "pilot",
                    "workflow": workflow,
                    "workflow_sha256": _workflow_sha256(workflow),
                },
            )
            observed_paths: list[str] = []

            def api(method, path, body=None, *, timeout):
                observed_paths.append(path)
                if path in {"/queue", "/history"}:
                    return {}
                self.fail(f"uncertain reconciliation must not submit: {method} {path}")

            with (
                patch("mythoframe.comfy_h3.ensure_comfy_running"),
                patch("mythoframe.comfy_h3._json_request", side_effect=api),
                patch("mythoframe.comfy_h3.source_rights_cleared", return_value=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "Automatic resubmission is blocked"):
                    provider.reconcile_submission(idempotency_key="uncertain-window")
            self.assertEqual(observed_paths, ["/queue", "/history"])

    def test_hard_crash_identity_reattaches_only_exact_listener_process_tree(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = _service_command(root, "comfy")
            root_facts = _ProcessFacts(
                pid=101,
                parent_pid=1,
                executable=expected[0],
                command_line=subprocess.list2cmdline(expected),
                creation_id="638900000000000000",
            )
            listener_facts = _ProcessFacts(202, 101, expected[0], "worker", "638900000000000001")
            snapshot = _RuntimeSnapshot(
                listeners=(("127.0.0.1", 202),),
                processes={101: root_facts, 202: listener_facts},
            )
            managed = _ManagedProcess(101, root_facts.creation_id)
            _write_service_identity(root, "comfy", managed, root_facts)
            with (
                patch.dict(_PROCESSES, {}, clear=True),
                patch("mythoframe.local_runtime._require_trusted_runtime"),
                patch("mythoframe.local_runtime._runtime_snapshot", return_value=snapshot),
                patch("mythoframe.local_runtime.atexit.register"),
            ):
                recovered = _reattach_managed_service(root, "comfy")
                self.assertIsNotNone(recovered)
                self.assertEqual(recovered.pid, 101)

                foreign = _RuntimeSnapshot(
                    listeners=(("127.0.0.1", 303),),
                    processes={101: root_facts, 303: _ProcessFacts(303, 1, "foreign.exe", "foreign", "2")},
                )
                with patch("mythoframe.local_runtime._runtime_snapshot", return_value=foreign):
                    with self.assertRaisesRegex(RuntimeError, "listener PID/process tree"):
                        from mythoframe.local_runtime import _validate_managed_listener

                        _validate_managed_listener(root, "comfy", managed)

    def test_stop_terminates_exact_revalidated_reattached_orphan(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            managed = _ManagedProcess(101, "638900000000000000", reattached=True)
            key = (str(root).lower(), "comfy")
            with (
                patch.dict(_PROCESSES, {key: managed}, clear=True),
                patch("mythoframe.local_runtime._json_get", return_value=None),
                patch("mythoframe.local_runtime._process_identity_alive", return_value=True),
                patch("mythoframe.local_runtime._require_trusted_runtime") as trusted,
                patch("mythoframe.local_runtime._validate_managed_listener") as validate,
                patch("mythoframe.local_runtime._terminate_process_tree") as terminate,
            ):
                stop_managed_services(root)
            trusted.assert_called_once_with(root, "comfy")
            validate.assert_called_once_with(root, "comfy", managed)
            terminate.assert_called_once_with("comfy", managed)
            self.assertNotIn(key, _PROCESSES)

    def test_start_persists_provisional_identity_before_listener_readiness(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            command = _service_command(root, "comfy")
            facts = _ProcessFacts(
                pid=101,
                parent_pid=1,
                executable=command[0],
                command_line=subprocess.list2cmdline(command),
                creation_id="638900000000000000",
            )
            process = MagicMock(pid=101)
            process.poll.return_value = None
            snapshot = _RuntimeSnapshot(listeners=(), processes={101: facts})
            key = (str(root).lower(), "comfy")
            log = root / ".mythoframe" / "logs" / "comfy.log"
            log.parent.mkdir(parents=True)
            with (
                patch.dict(_PROCESSES, {}, clear=True),
                patch("mythoframe.local_runtime.subprocess.Popen", return_value=process),
                patch("mythoframe.local_runtime._runtime_snapshot", return_value=snapshot),
                patch("mythoframe.local_runtime._write_service_identity") as write_identity,
                patch("mythoframe.local_runtime.atexit.register"),
            ):
                _start_managed(root, "comfy", command, root, log, environment={"PATH": "safe"})
                stored = _PROCESSES[key]
            self.assertEqual(stored.creation_id, facts.creation_id)
            write_identity.assert_called_once_with(root, "comfy", stored, facts)

    def test_start_inspection_failure_terminates_exact_spawned_process(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            command = _service_command(root, "comfy")
            process = MagicMock(pid=101)
            process.poll.return_value = None
            key = (str(root).lower(), "comfy")
            log = root / ".mythoframe" / "logs" / "comfy.log"
            log.parent.mkdir(parents=True)
            with (
                patch.dict(_PROCESSES, {}, clear=True),
                patch("mythoframe.local_runtime.subprocess.Popen", return_value=process),
                patch("mythoframe.local_runtime._runtime_snapshot", side_effect=RuntimeError("inspection failed")),
                patch("mythoframe.local_runtime._terminate_process_tree") as terminate,
                patch("mythoframe.local_runtime._remove_service_identity"),
            ):
                with self.assertRaisesRegex(RuntimeError, "inspection failed"):
                    _start_managed(root, "comfy", command, root, log, environment={"PATH": "safe"})
                spawned = terminate.call_args.args[1]
            self.assertEqual(spawned.pid, 101)
            self.assertIs(spawned.popen, process)
            terminate.assert_called_once_with("comfy", spawned)
            self.assertNotIn(key, _PROCESSES)

    def test_upload_staging_rejects_link_escape_and_cleanup_does_not_traverse_it(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            uploads = root / ".mythoframe" / "staging" / "uploads"
            uploads.parent.mkdir(parents=True)
            try:
                uploads.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symbolic links unavailable: {exc}")
            with self.assertRaisesRegex(ValueError, "symlink, junction, or reparse"):
                stage_upload(
                    root,
                    asset_type="reference",
                    filename="face.png",
                    content_type="image/png",
                    declared_length=8,
                    stream=io.BytesIO(b"\x89PNG\r\n\x1a\n"),
                )
            self.assertEqual(list(outside.iterdir()), [])
            with self.assertRaisesRegex(ValueError, "symlink, junction, or reparse"):
                cleanup_staging(root, max_age_seconds=0)

    def test_workflow_bounds_reference_pixels_and_prompt_wrapper_is_not_duplicated(self) -> None:
        nodes = flux_consistent_first_frame_nodes(
            identity_prompt="same face",
            storyboard_prompt="rainy street",
            width=1344,
            height=768,
            h3_width=960,
            h3_height=544,
            identity_seed=1,
            shot_seed=2,
            filename_prefix="movie/shot",
            save_character_reference=True,
            identity_image_name="reference.png",
        )
        self.assertEqual(nodes["213"]["class_type"], "ImageScaleToTotalPixels")
        self.assertEqual(nodes["213"]["inputs"]["megapixels"], 1.0)
        self.assertEqual(nodes["213"]["inputs"]["resolution_steps"], 1)
        self.assertEqual(nodes["222"]["inputs"]["pixels"], ["213", 0])
        self.assertEqual(nodes["234"]["class_type"], "ImageScale")
        self.assertEqual(nodes["234"]["inputs"]["image"], ["233", 0])
        self.assertEqual(nodes["234"]["inputs"]["width"], 960)
        self.assertEqual(nodes["234"]["inputs"]["height"], 544)
        environment_nodes = flux_consistent_first_frame_nodes(
            identity_prompt="same face",
            storyboard_prompt="empty rainy street, no people",
            width=1344,
            height=768,
            h3_width=960,
            h3_height=544,
            identity_seed=1,
            shot_seed=2,
            filename_prefix="movie/shot",
            save_character_reference=False,
            use_identity_reference=False,
        )
        self.assertEqual(environment_nodes["225"]["inputs"]["positive"], ["220", 0])
        self.assertNotIn("222", environment_nodes)
        self.assertNotIn("213", environment_nodes)
        prompt = h3_image_prompt(
            "integrated_multimodal_description: [Shot 1] subject walks\n"
            "overall_soundscape: rain"
        )
        self.assertEqual(prompt.count("integrated_multimodal_description:"), 1)

    def test_runtime_contains_legacy_publisher_pins(self) -> None:
        from mythoframe import local_runtime
        digests = {
            "642ba5e91c5f6310b11797acf79484d2248df5e09c6bb27696a25c99e68bdb72",
            "7b4f6ce09c1f2c3b21561b323779beaf3ca3c7012f8e4522605a13cbbb19f0b8",
            "e889202c41dafb67b10d67b97f0d8541508036a6090af23425a5c2615d03c47a",
            "35a88d51044231fe332301d7a62aa81e3f2cba62febeb446e2c1e3e0ef76f2c6",
            "7c1f131492e7eddacaac9069a61b81bdd39de5cc96561e677c5eab1cdce5e522",
            "8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48",
            "97ed34fe0567e436200f2faee3939b88f2b5d99f8af2a4dc16532c4245c0ccb6",
            "6c671498573ac2f7a5501502ccce8d2b08ea6ca2f661c458e708f36b36edfc5a",
            "d64f3a68e1cc4f9f4e29b6e0da38a0204fe9a49f2d4053f0ec1fa1ca02f9c4b5",
            "49fafd45f8fd7aa8d31ab2a22d14d91b536c34494a5cfe31eb5d89c2fa266abb",
            "2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e",
            COMFY_PROTECTED_TREE_SHA256,
            OLLAMA_MODEL_MANIFEST_SHA256,
        }
        runtime_pins = set(local_runtime.MODEL_SHA256.values()) | {
            local_runtime.COMFY_ARCHIVE_SHA256, local_runtime.OLLAMA_ARCHIVE_SHA256,
            local_runtime.COMFY_PROTECTED_TREE_SHA256, local_runtime.OLLAMA_MODEL_MANIFEST_SHA256,
        }
        self.assertTrue(digests <= runtime_pins)


if __name__ == "__main__":
    import unittest

    unittest.main()
