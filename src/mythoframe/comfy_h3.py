"""MiniMax H3 adapter for a loopback-only ComfyUI server."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import math
import os
import re
import secrets
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mythoframe.local_runtime import (
    COMFY_URL,
    COMFY_IMAGE_TOOL_PROFILES,
    COMFY_RELAY_PROFILES,
    FLUX_MODELS,
    LEGACY_FLUX_MODELS,
    H3_MODELS,
    H3_TURBO_MODELS,
    UPSCALE_MODELS,
    confined_workspace_path,
    comfy_root,
    comfy_profile,
    comfy_profile_root,
    ensure_comfy_running,
    path_is_link_or_junction,
    require_flux_models,
    require_h3_models,
    require_h3_turbo_models,
    require_upscale_models,
    require_relay_models,
    relay_model_paths,
    require_deflicker_model,
)
from mythoframe.jobs import JobStore
from mythoframe.power import awake_clock_sample
from mythoframe.media import inspect_media_file, load_asset_manifest
from mythoframe.project import project_dir
from mythoframe.release_readiness import local_generation_permitted as source_rights_cleared
from mythoframe.provider_runtime import (
    CollectedArtifact,
    ProviderCollection,
    ProviderPoll,
    ProviderSettings,
    ProviderSubmission,
)
from mythoframe.storage import atomic_copy_stream, atomic_copy_file, atomic_write_text, project_lock


H3_PROVIDER_ID = "local_minimax_h3"
MAX_COMFY_JSON_BYTES = 32 * 1024 * 1024
MAX_COMFY_UPLOAD_RESPONSE_BYTES = 1024 * 1024
MAX_COMFY_IMAGE_BYTES = 25 * 1024 * 1024
MAX_COMFY_VIDEO_BYTES = 500 * 1024 * 1024
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def local_h3_settings() -> ProviderSettings:
    return ProviderSettings(
        provider_id=H3_PROVIDER_ID,
        model="MiniMax-H3-Base-FL2VA-INT8",
        mode="local",
        max_concurrency=1,
        candidate_limit=4,
        timeout_seconds=3600,
        paid=False,
        unit_cost=0.0,
        currency="LOCAL",
        idempotent_submit=False,
        supports_submission_reconciliation=True,
    )


class ComfyH3Provider:
    """Submit H3 API-format workflows and collect their native-audio videos."""

    def __init__(self, workspace_root: Path, settings: ProviderSettings | None = None) -> None:
        self.workspace_root = workspace_root.resolve()
        self.settings = settings or local_h3_settings()
        self.root = confined_workspace_path(self.workspace_root, ".mythoframe", "comfy-h3")
        self._verified_node_types: set[str] = set()
        self._node_schemas: dict[str, dict[str, Any]] = {}

    def submit(self, *, idempotency_key: str, input: dict[str, Any]) -> ProviderSubmission:
        stage = str(input.get("stage") or "")
        if stage not in {"video", "shot_bundle"}:
            raise ValueError("The local MiniMax H3 provider accepts video or shot_bundle jobs.")
        candidate_count = _positive_int(input.get("candidate_count"), "candidate_count")
        if stage == "video" and candidate_count != 1:
            raise ValueError("A local H3 video job produces exactly one candidate.")
        if stage == "shot_bundle" and candidate_count not in {2, 3, 4}:
            raise ValueError(
                "A local shot bundle produces an entry storyboard, video, optional exit keyframe, and optional cast reference."
            )
        project_slug = str(input.get("project_slug") or "").strip()
        if not project_slug:
            raise ValueError("Local H3 jobs require project_slug.")
        project = project_dir(self.workspace_root, project_slug)
        if not source_rights_cleared(project):
            raise ValueError(
                "Local H3 generation requires a canonical, evidenced source-rights clearance."
            )
        existing = self.reconcile_submission(idempotency_key=idempotency_key)
        if existing is not None:
            return ProviderSubmission(
                existing.remote_id,
                replayed=True,
                metadata={**(existing.metadata or {}), "reconciled": True},
            )
        operation = str(input.get("operation") or "generate").strip().lower()
        if operation == "upscale":
            return self._submit_upscale(idempotency_key=idempotency_key, input=input)
        if operation != "generate":
            raise ValueError("The local H3 provider received an unsupported operation.")
        if input.get("context_windows") is not None:
            if comfy_profile(self.workspace_root) not in COMFY_IMAGE_TOOL_PROFILES:
                raise ValueError("Native H3 context windows require a verified Comfy0.44+ profile.")
            if not isinstance(input["context_windows"], dict):
                raise ValueError("context_windows must be an explicit settings object.")
        shot_number = _positive_int(input.get("shot_number"), "shot_number")
        prompt = _bounded_text(input.get("prompt"), "prompt", 30_000)
        width, height = _dimensions(input.get("width"), input.get("height"))
        generation_profile = _generation_tuple(
            input.get("generation_profile"),
            width,
            height,
            width,
            height,
            allow_raw_output=True,
        )[0]
        duration = _duration(input.get("duration"))
        length = aligned_frame_count(duration)
        from mythoframe.speech_pipeline import resolve_guides
        fixed_guides = resolve_guides(self.workspace_root, project, input, duration)
        require_h3_models(self.workspace_root)
        ensure_comfy_running(self.workspace_root)
        seed = _seed(input.get("seed"), idempotency_key)
        steps = int(input.get("steps") or 20)
        sampler = str(input.get("sampler") or "res_multistep").strip()
        turbo_lora = str(input.get("turbo_lora") or "").strip()
        sigma_shift_video = float(input.get("sigma_shift_video") or 0.0)
        sigma_shift_audio = float(input.get("sigma_shift_audio") or 0.0)
        if turbo_lora:
            if (
                turbo_lora != H3_TURBO_MODELS["fl2va_8step"]
                or steps != 8
                or sampler != "euler"
                or sigma_shift_video != 12.0
                or sigma_shift_audio != 3.0
            ):
                raise ValueError("The H3 Turbo profile must use the pinned official 8-step LoRA, Euler sampler, and 12/3 sigma shifts.")
            require_h3_turbo_models(self.workspace_root)
        elif steps != 20 or sampler != "res_multistep" or sigma_shift_video or sigma_shift_audio:
            raise ValueError("The H3 Base profile must use the validated 20-step res_multistep workflow without Turbo sigma shifts.")
        source_image = str(input.get("source_image") or "").strip()
        identity_prompt = str(input.get("identity_prompt") or "").strip()
        identity_source_image = str(input.get("identity_source_image") or "").strip()
        storyboard_prompt = str(input.get("storyboard_prompt") or "").strip()
        last_frame_prompt = str(input.get("last_frame_prompt") or "").strip()
        world_prompt = str(input.get("world_prompt") or "").strip()
        use_identity_reference = input.get("use_identity_reference") is True
        save_character_reference = input.get("save_character_reference") is True
        character_id = str(input.get("character_id") or "cast-lock").strip()
        asset_version = _positive_int(input.get("asset_version", 1), "asset_version")
        reference_version = _positive_int(
            input.get("reference_version", asset_version), "reference_version"
        )
        stable_suffix = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20]

        workflow = h3_api_workflow(
            prompt=prompt,
            width=width,
            height=height,
            length=length,
            seed=seed,
            steps=steps,
            sampler=sampler,
            turbo_lora=turbo_lora,
            sigma_shift_video=sigma_shift_video,
            sigma_shift_audio=sigma_shift_audio,
            context_windows=input.get("context_windows"),
            filename_prefix=(
                f"mythoframe/{project_slug}/shot_{shot_number:03d}/"
                f"{hashlib.sha256(idempotency_key.encode('utf-8')).hexdigest()[:12]}"
            ),
        )
        uploaded_name = ""
        prepared = input.get("prepared_frames")
        prepared_hashes: dict[str, str] = {}
        if prepared is not None:
            if stage != "shot_bundle" or source_image or not isinstance(prepared, dict):
                raise ValueError("Prepared frames require a shot_bundle without source_image.")
            required = {"entry"}
            if last_frame_prompt:
                required.add("exit")
            if save_character_reference:
                required.add("cast")
            if set(prepared) != required:
                raise ValueError("Prepared frames must exactly cover entry, planned exit, and saved cast.")
            if candidate_count != 1 + len(required):
                raise ValueError("Prepared frame count must match the frozen bundle candidate count.")
            names: dict[str, str] = {}
            for role in sorted(required):
                source = _prepared_frame_source(self.workspace_root, project_slug, prepared[role])
                prepared_hashes[role] = _file_sha256(source)
                names[role] = self._upload_image(
                    source, f"prepared:{role}:{idempotency_key}", expected_sha256=prepared[role]["sha256"]
                )
            workflow.update(prepared_frame_nodes(names, width, height, f"mythoframe/{project_slug}/shot_{shot_number:03d}"))
            workflow["104"]["inputs"]["first_frame"] = ["234", 0]
            if "exit" in names:
                workflow["104"]["inputs"]["last_frame"] = ["254", 0]
            workflow["104"]["inputs"]["prompt"] = h3_image_prompt(
                prompt,
                has_last_frame="exit" in names,
                frame_count=length,
            )
        elif source_image:
            if stage == "shot_bundle":
                raise ValueError("Use hash-bound prepared_frames for a precomputed shot_bundle.")
            source = _project_source_image(self.workspace_root, project_slug, source_image)
            uploaded_name = self._upload_image(source, idempotency_key)
            workflow["25"] = {
                "class_type": "LoadImage",
                "inputs": {"image": uploaded_name},
            }
            workflow["104"]["inputs"]["first_frame"] = ["25", 0]
            workflow["104"]["inputs"]["prompt"] = h3_image_prompt(
                prompt,
                frame_count=length,
            )
        elif stage == "shot_bundle":
            require_flux_models(self.workspace_root)
            identity_prompt = _bounded_text(identity_prompt, "identity_prompt", 20_000)
            storyboard_prompt = _bounded_text(storyboard_prompt or prompt, "storyboard_prompt", 20_000)
            identity_seed = _seed(input.get("identity_seed"), f"identity:{project_slug}")
            identity_uploaded_name = ""
            if identity_source_image:
                identity_source = _project_source_image(
                    self.workspace_root, project_slug, identity_source_image
                )
                identity_uploaded_name = self._upload_image(
                    identity_source, f"identity:{idempotency_key}"
                )
            workflow.update(
                flux_consistent_first_frame_nodes(
                    identity_prompt=identity_prompt,
                    storyboard_prompt=storyboard_prompt,
                    last_frame_prompt=last_frame_prompt,
                    world_prompt=world_prompt,
                    width=_reference_dimensions(width, height)[0],
                    height=_reference_dimensions(width, height)[1],
                    h3_width=width,
                    h3_height=height,
                    identity_seed=identity_seed,
                    shot_seed=_seed(input.get("storyboard_seed"), f"entry:{idempotency_key}"),
                    last_frame_seed=_seed(input.get("last_frame_seed"), f"exit:{idempotency_key}"),
                    world_seed=_seed(input.get("world_seed"), f"world:{idempotency_key}"),
                    filename_prefix=f"mythoframe/{project_slug}/shot_{shot_number:03d}",
                    save_character_reference=save_character_reference,
                    identity_image_name=identity_uploaded_name,
                    use_identity_reference=use_identity_reference,
                )
            )
            workflow["104"]["inputs"]["first_frame"] = ["234", 0]
            if last_frame_prompt:
                workflow["104"]["inputs"]["last_frame"] = ["254", 0]
            workflow["104"]["inputs"]["prompt"] = h3_image_prompt(
                prompt,
                has_last_frame=bool(last_frame_prompt),
                frame_count=length,
            )

        staged_fixed_voice = []
        if fixed_guides:
            from mythoframe.speech_pipeline import stage_audio, bind_guides
            names = []
            for guide in fixed_guides:
                name, digest = stage_audio(self.workspace_root, project, guide, idempotency_key)
                names.append(name)
                staged_fixed_voice.append({"name": name, "sha256": digest})
            workflow = bind_guides(workflow, fixed_guides, names)
        self._preflight_node_types(workflow)
        record = {
            "idempotency_key": idempotency_key,
            "project_slug": project_slug,
            "shot_number": shot_number,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "fixed_voice_job_id": input.get("fixed_voice_job_id"),
            "speech_mode": input.get("speech_mode", "native"),
            "fixed_voice_guides": fixed_guides,
            "staged_fixed_voice": staged_fixed_voice,
            "runtime_profile": comfy_profile(self.workspace_root),
            "source_image": source_image,
            "prepared_frame_sha256": prepared_hashes,
            "prepared_frames": prepared if prepared_hashes else {},
            "uploaded_name": uploaded_name,
            "width": width,
            "height": height,
            "output_width": width,
            "output_height": height,
            "upscale_model": "",
            "operation": "generate",
            "generation_profile": generation_profile,
            "studio_version": int(input.get("studio_version") or 1),
            "duration_requested": duration,
            "frame_count": length,
            "steps": steps,
            "sampler": sampler,
            "turbo_lora": turbo_lora,
            "sigma_shift_video": sigma_shift_video,
            "sigma_shift_audio": sigma_shift_audio,
            "seed": seed,
            "stage": stage,
            "entry_boundary_id": str(input.get("entry_boundary_id") or ""),
            "exit_boundary_id": str(input.get("exit_boundary_id") or ""),
            "continuity_mode": str(input.get("continuity_mode") or ""),
            "transition_out": str(input.get("transition_out") or "cut"),
            "storyboard_prompt_sha256": hashlib.sha256(storyboard_prompt.encode("utf-8")).hexdigest(),
            "storyboard_seed": _seed(input.get("storyboard_seed"), f"entry:{idempotency_key}"),
            "world_prompt_sha256": hashlib.sha256(world_prompt.encode("utf-8")).hexdigest() if world_prompt else "",
            "world_seed": _seed(input.get("world_seed"), f"world:{idempotency_key}"),
            "last_frame_prompt_sha256": hashlib.sha256(last_frame_prompt.encode("utf-8")).hexdigest() if last_frame_prompt else "",
            "last_frame_seed": _seed(input.get("last_frame_seed"), f"exit:{idempotency_key}"),
            "has_exit_keyframe": bool(last_frame_prompt),
            "identity_prompt_sha256": (
                hashlib.sha256(identity_prompt.encode("utf-8")).hexdigest()
                if identity_prompt else ""
            ),
            "identity_source_image": identity_source_image,
            "character_id": character_id,
            "character_ids": [str(value) for value in input.get("character_ids", [])]
            if isinstance(input.get("character_ids"), list) else [],
            "use_identity_reference": use_identity_reference,
            "save_character_reference": save_character_reference,
            "asset_version": asset_version,
            "reference_version": reference_version,
            "stable_suffix": stable_suffix,
            "workflow": workflow,
            "workflow_sha256": _workflow_sha256(workflow),
            "missing_observations": 0,
            "restart_resubmissions": 0,
            "submit_intent_utc": _utc_stamp(),
        }
        # The intent and exact workflow are durable before network I/O. If the
        # process dies after Comfy accepts but before its id is recorded,
        # reconciliation can find the exact workflow in the live queue or the
        # complete size-bounded history response; uncertainty fails closed.
        self._write_intent(idempotency_key, record)
        response = _json_request("POST", "/prompt", {"prompt": workflow}, timeout=60.0)
        prompt_id = str(response.get("prompt_id") or "").strip()
        errors = response.get("node_errors")
        if not prompt_id:
            raise RuntimeError(
                "ComfyUI rejected the H3 workflow: "
                + json.dumps(errors or response, ensure_ascii=False)[:2000]
            )
        record["remote_id"] = prompt_id
        record["active_remote_id"] = prompt_id
        record["submitted_utc"] = _utc_stamp()
        self._write_record(prompt_id, record)
        return ProviderSubmission(
            prompt_id,
            metadata={
                "shot_number": shot_number,
                "frame_count": length,
                "seed": seed,
                "local": True,
                "generation_profile": generation_profile,
                "generation_dimensions": [width, height],
                "workflow_sha256": record["workflow_sha256"],
                "steps": steps,
                "sampler": sampler,
                "turbo_lora": turbo_lora,
            },
        )

    def _submit_upscale(
        self,
        *,
        idempotency_key: str,
        input: dict[str, Any],
    ) -> ProviderSubmission:
        project_slug = str(input.get("project_slug") or "").strip()
        shot_number = _positive_int(input.get("shot_number"), "shot_number")
        source_job_id = str(input.get("source_job_id") or "").strip()
        if not source_job_id:
            raise ValueError("Local enhancement requires a frozen source_job_id.")
        source, source_candidate_id = _source_video_for_job(
            self.workspace_root,
            project_slug,
            source_job_id,
            shot_number,
        )
        source_width = int(input.get("source_width") or 0)
        source_height = int(input.get("source_height") or 0)
        output_width = int(input.get("output_width") or 0)
        output_height = int(input.get("output_height") or 0)
        generation_profile, _aspect = _generation_tuple(
            input.get("generation_profile"),
            source_width,
            source_height,
            output_width,
            output_height,
        )
        upscale_model = str(input.get("upscale_model") or "").strip()
        if upscale_model == UPSCALE_MODELS["relay_x2"]:
            if comfy_profile(self.workspace_root) not in COMFY_RELAY_PROFILES:
                raise ValueError("RelayVSR delivery requires the reviewed Comfy0.47 profile.")
            require_relay_models(self.workspace_root)
            model_path = relay_model_paths(self.workspace_root)["relay_x2"]
        elif upscale_model == UPSCALE_MODELS["realesrgan_x2"]:
            require_upscale_models(self.workspace_root)
            model_path = confined_workspace_path(self.workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "upscale_models", upscale_model)
        else:
            raise ValueError("Local enhancement requires a pinned, supported upscaler.")
        ensure_comfy_running(self.workspace_root)
        # Raw H3 and its 32B encoder are durable already. Release their cached
        # residency before the different finishing model, not between raw shots.
        _json_request("POST", "/free", {"unload_models": True, "free_memory": True}, timeout=30.0)
        staged_name = self._stage_video(source, idempotency_key)
        stable_suffix = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20]
        workflow = upscale_api_workflow(
            input_name=staged_name,
            upscale_model=upscale_model,
            output_width=output_width,
            output_height=output_height,
            filename_prefix=(
                f"mythoframe/{project_slug}/shot_{shot_number:03d}/"
                f"enhanced_{stable_suffix[:12]}"
            ),
        )
        deflicker_strength = input.get("deflicker_strength", 0)
        if deflicker_strength != 0:
            if comfy_profile(self.workspace_root) not in COMFY_RELAY_PROFILES:
                raise ValueError("Video deflicker requires the reviewed Comfy0.47 profile.")
            from mythoframe.video_finishing import apply_deflicker
            workflow = apply_deflicker(workflow, strength=deflicker_strength)
            require_deflicker_model(self.workspace_root)
        self._preflight_node_types(workflow)
        source_sha256 = _file_sha256(source)
        record = {
            "idempotency_key": idempotency_key,
            "project_slug": project_slug,
            "shot_number": shot_number,
            "stage": "video",
            "operation": "upscale",
            "source_job_id": source_job_id,
            "source_candidate_id": source_candidate_id,
            "source_video": source.relative_to(project_dir(self.workspace_root, project_slug)).as_posix(),
            "source_sha256": source_sha256,
            "source_width": source_width,
            "source_height": source_height,
            "output_width": output_width,
            "output_height": output_height,
            "upscale_model": upscale_model,
            "upscale_model_sha256": _file_sha256(model_path),
            "upscale_vae_sha256": _file_sha256(relay_model_paths(self.workspace_root)["relay_vae"]) if upscale_model == UPSCALE_MODELS["relay_x2"] else None,
            "deflicker_strength": deflicker_strength,
            "generation_profile": generation_profile,
            "character_ids": [str(value) for value in input.get("character_ids", [])]
            if isinstance(input.get("character_ids"), list) else [],
            "use_identity_reference": input.get("use_identity_reference") is True,
            "studio_version": int(input.get("studio_version") or 2),
            "asset_version": _positive_int(input.get("asset_version", 2), "asset_version"),
            "stable_suffix": stable_suffix,
            "staged_name": staged_name,
            "runtime_profile": comfy_profile(self.workspace_root),
            "workflow": workflow,
            "workflow_sha256": _workflow_sha256(workflow),
            "native_audio_passthrough": True,
            "audio_passthrough_method": "ffmpeg_stream_copy_from_raw_h3_after_visual_upscale",
            "missing_observations": 0,
            "restart_resubmissions": 0,
            "submit_intent_utc": _utc_stamp(),
        }
        self._write_intent(idempotency_key, record)
        response = _json_request("POST", "/prompt", {"prompt": workflow}, timeout=60.0)
        prompt_id = str(response.get("prompt_id") or "").strip()
        if not prompt_id:
            raise RuntimeError(
                "ComfyUI rejected the visual enhancement workflow: "
                + json.dumps(response.get("node_errors") or response, ensure_ascii=False)[:2000]
            )
        record["remote_id"] = prompt_id
        record["active_remote_id"] = prompt_id
        record["submitted_utc"] = _utc_stamp()
        self._write_record(prompt_id, record)
        return ProviderSubmission(
            prompt_id,
            metadata={
                "shot_number": shot_number,
                "local": True,
                "operation": "upscale",
                "source_job_id": source_job_id,
                "generation_profile": generation_profile,
                "source_dimensions": [source_width, source_height],
                "output_dimensions": [output_width, output_height],
                "workflow_sha256": record["workflow_sha256"],
            },
        )

    def reconcile_submission(self, *, idempotency_key: str) -> ProviderSubmission | None:
        record = self._find_record_by_idempotency_key(idempotency_key)
        if record is not None:
            remote_id = str(record.get("original_remote_id") or record.get("remote_id") or "").strip()
            if not remote_id:
                return None
            _safe_remote_id(remote_id)
            return ProviderSubmission(
                remote_id,
                replayed=True,
                metadata={"local": True, "reconciled": True},
            )
        intent = self._read_intent(idempotency_key)
        if intent is None:
            return None
        workflow = intent.get("workflow")
        if not isinstance(workflow, dict) or not workflow:
            raise RuntimeError("The durable H3 submit intent has no frozen workflow.")
        if intent.get("workflow_sha256") != _workflow_sha256(workflow):
            raise RuntimeError("The durable H3 submit intent workflow was changed.")
        project_slug = str(intent.get("project_slug") or "").strip()
        if not project_slug or not source_rights_cleared(
            project_dir(self.workspace_root, project_slug)
        ):
            raise ValueError(
                "Local H3 reconciliation requires current canonical source-rights clearance."
            )
        ensure_comfy_running(self.workspace_root)
        remote_id = self._find_remote_for_workflow(workflow)
        intent["last_reconciliation_utc"] = _utc_stamp()
        intent["last_reconciliation_result"] = "found" if remote_id else "unresolved_absence"
        self._write_intent(idempotency_key, intent)
        if not remote_id:
            raise RuntimeError(
                "ComfyUI has no authoritative record of the durable submit intent. "
                "Automatic resubmission is blocked because the original prompt may have been accepted; "
                "resolve or abandon this task explicitly before creating a fresh retry."
            )
        intent["remote_id"] = remote_id
        intent["active_remote_id"] = remote_id
        intent["submitted_utc"] = intent.get("submit_intent_utc") or _utc_stamp()
        intent["recovered_from_submit_intent"] = True
        self._write_record(remote_id, intent)
        _safe_remote_id(remote_id)
        return ProviderSubmission(
            remote_id,
            replayed=True,
            metadata={"local": True, "reconciled": True, "submit_intent_recovered": True},
        )

    def poll(self, remote_id: str) -> ProviderPoll:
        _safe_remote_id(remote_id)
        record = self._read_record(remote_id)
        if self._cached_collection_paths(remote_id, record):
            return ProviderPoll(
                "ready",
                1.0,
                "The verified local collection cache is ready for canonical import.",
            )
        ensure_comfy_running(self.workspace_root)
        active_remote_id = _active_remote_id(record, remote_id)
        history = _history(active_remote_id)
        if history:
            status = history.get("status", {})
            if isinstance(status, dict) and status.get("completed") is False:
                messages = status.get("messages", [])
                return ProviderPoll("failed", message=_execution_error(messages))
            outputs = history.get("outputs")
            video = _output_descriptor(history, "92", {".mp4", ".webm", ".mkv", ".mov"})
            if video is not None:
                if int(record.get("missing_observations") or 0):
                    record["missing_observations"] = 0
                    self._write_record(remote_id, record)
                return ProviderPoll("ready", 1.0, "H3 video and native audio are ready.")
            messages = status.get("messages", []) if isinstance(status, dict) else []
            if _execution_error(messages):
                return ProviderPoll("failed", message=_execution_error(messages))
            if isinstance(outputs, dict) and outputs and isinstance(status, dict) and status.get("completed") is True:
                return ProviderPoll(
                    "failed",
                    message="ComfyUI completed only a partial workflow and did not save the H3 video output.",
                )
        queue = _json_request("GET", "/queue", timeout=10.0)
        position, running = _queue_position(queue, active_remote_id)
        if running:
            timeout_message = self._watchdog(record, remote_id, "running")
            if timeout_message:
                _json_request("POST", "/interrupt", {"prompt_id": active_remote_id}, timeout=10.0)
                return ProviderPoll("failed", message=timeout_message)
            return ProviderPoll("pending", 0.5, "H3 is sampling the shot locally.")
        if position is not None:
            timeout_message = self._watchdog(record, remote_id, "queued")
            if timeout_message:
                _json_request("POST", "/queue", {"delete": [active_remote_id]}, timeout=10.0)
                return ProviderPoll("failed", message=timeout_message)
            return ProviderPoll("pending", 0.05, f"Queued locally at position {position + 1}.")
        return self._handle_missing_prompt(remote_id, record)

    def _watchdog(self, record: dict[str, Any], remote_id: str, state: str) -> str:
        now = datetime.now(timezone.utc)
        session, awake = awake_clock_sample()
        prior_state = str(record.get("watchdog_state") or "")
        elapsed = float(record.get("watchdog_awake_seconds") or 0)
        if not math.isfinite(elapsed) or elapsed < 0 or not math.isfinite(awake):
            raise ValueError("Invalid persisted H3 awake-time watchdog state.")
        if prior_state != state:
            record["watchdog_state"] = state
            record["watchdog_since_utc"] = now.isoformat()
            elapsed = 0.0
        elif record.get("watchdog_clock_session") == session:
            previous = float(record["watchdog_awake_sample"])
            if not math.isfinite(previous) or awake < previous:
                raise ValueError("H3 awake-time clock moved backwards within a worker session.")
            elapsed += awake - previous
        # On upgrade a legacy UTC interval cannot tell sleep from a stall, so
        # start monitoring from here once. On restart retain accumulated awake
        # time, excluding only the interval when this worker wasn't monitoring.
        record.update(watchdog_clock_session=session, watchdog_awake_sample=awake,
                      watchdog_awake_seconds=elapsed, watchdog_last_observed_utc=now.isoformat())
        self._write_record(remote_id, record)
        if elapsed <= self.settings.timeout_seconds:
            return ""
        return (
            f"Local H3 remained {state} for more than "
            f"{int(self.settings.timeout_seconds)} seconds of monitored awake time. The exact Comfy prompt was cancelled; "
            "inspect GPU/runtime logs, then retry the durable task."
        )

    def collect(self, remote_id: str) -> ProviderCollection:
        record = self._read_record(remote_id)
        active_remote_id = _active_remote_id(record, remote_id)
        cached_outputs = self._cached_collection_paths(remote_id, record)
        history = {} if cached_outputs else _history(active_remote_id)
        if not history and not cached_outputs:
            raise RuntimeError("ComfyUI has no completed history for this H3 job.")
        if cached_outputs:
            destination = cached_outputs["video"]
        else:
            descriptor = _output_descriptor(history, "92", {".mp4", ".webm", ".mkv", ".mov"})
            if descriptor is None:
                raise RuntimeError("ComfyUI completed H3 but did not report a saved video.")
            destination = self._download_output(remote_id, descriptor)
        operation = str(record.get("operation") or "generate")
        if operation == "upscale":
            source = _project_source_file(
                self.workspace_root,
                str(record.get("project_slug") or ""),
                str(record.get("source_video") or ""),
                label="enhancement source video",
            )
            if _file_sha256(source) != str(record.get("source_sha256") or ""):
                raise ValueError("The raw H3 source changed before native-audio remux.")
            destination = _remux_source_audio(
                project_dir(self.workspace_root, str(record.get("project_slug") or "")),
                destination,
                source,
            )
        filename = destination.name
        shot_number = _positive_int(record.get("shot_number"), "shot_number")
        content_type = mimetypes.guess_type(filename)[0] or "video/mp4"
        stable_suffix = str(record.get("stable_suffix") or hashlib.sha256(
            str(record.get("idempotency_key") or remote_id).encode("utf-8")
        ).hexdigest()[:20])
        candidate_id = f"h3-{stable_suffix}-s{shot_number:03d}"
        asset_version = _positive_int(record.get("asset_version", 1), "asset_version")
        reference_version = _positive_int(
            record.get("reference_version", asset_version), "reference_version"
        )
        collected_media = inspect_media_file(destination, declared_mime=content_type)
        expected_width = int(record.get("output_width") or record.get("width") or 0)
        expected_height = int(record.get("output_height") or record.get("height") or 0)
        if (
            (collected_media.get("width"), collected_media.get("height"))
            != (expected_width, expected_height)
            or abs(float(collected_media.get("frame_rate") or 0.0) - 24.0) > 0.01
            or collected_media.get("has_audio") is not True
        ):
            raise RuntimeError(
                "Collected local video does not match its frozen dimensions/24-fps/native-audio contract: "
                + json.dumps(collected_media, ensure_ascii=False)
            )
        project = project_dir(self.workspace_root, str(record.get("project_slug") or ""))
        audio_pcm_sha256 = _decoded_audio_sha256(project, destination)
        if operation == "upscale":
            source_media = inspect_media_file(source, declared_mime="video/mp4")
            if (
                source_media.get("has_audio") is not True
                or source_media.get("audio_sample_rate") != collected_media.get("audio_sample_rate")
                or source_media.get("audio_channels") != collected_media.get("audio_channels")
                or _decoded_audio_sha256(project, source) != audio_pcm_sha256
            ):
                raise RuntimeError("Enhanced delivery did not preserve the exact decoded H3 audio.")
            record["source_media"] = source_media
        record["collected_file"] = str(destination)
        record["collected_sha256"] = _file_sha256(destination)
        record["collected_media"] = collected_media
        record["decoded_audio_sha256"] = audio_pcm_sha256
        record["collected_utc"] = _utc_stamp()
        self._write_record(remote_id, record)
        artifacts: list[CollectedArtifact] = []
        if str(record.get("stage") or "") == "shot_bundle":
            if cached_outputs:
                storyboard = cached_outputs["storyboard"]
            elif record.get("prepared_frames"):
                storyboard = self._frozen_frame_artifact(record, "entry", remote_id)
            else:
                storyboard_descriptor = _output_descriptor(history, "291", {".png", ".jpg", ".jpeg", ".webp"})
                if storyboard_descriptor is None:
                    raise RuntimeError("The local shot bundle did not save its storyboard first frame.")
                storyboard = self._download_output(remote_id, storyboard_descriptor)
            artifacts.append(
                CollectedArtifact(
                    source_path=storyboard,
                    asset_type="storyboard",
                    filename=storyboard.name,
                    content_type=mimetypes.guess_type(storyboard.name)[0] or "image/png",
                    candidate_id=f"flux-story-{stable_suffix[:18]}-s{shot_number:03d}",
                    shot_number=shot_number,
                    version=asset_version,
                    notes=(
                        "Hash-bound reviewed first frame, reused without regeneration; original image generator is not inferred."
                        if record.get("prepared_frame_sha256", {}).get("entry") else
                        "FLUX first frame generated from the locked character reference latent"
                        + (" supplied by the user." if record.get("identity_source_image") else ".")
                    ),
                    generated_utc=str(record.get("submitted_utc") or ""),
                    sound_disposition="unreviewed",
                    label="entry_keyframe",
                    provenance_settings=_image_generation_provenance(record, storyboard, "entry"),
                )
            )
            if record.get("has_exit_keyframe") is True:
                if cached_outputs:
                    exit_keyframe = cached_outputs["exit_keyframe"]
                elif record.get("prepared_frames"):
                    exit_keyframe = self._frozen_frame_artifact(record, "exit", remote_id)
                else:
                    exit_descriptor = _output_descriptor(history, "292", {".png", ".jpg", ".jpeg", ".webp"})
                    if exit_descriptor is None:
                        raise RuntimeError("The local shot bundle did not save its planned exit keyframe.")
                    exit_keyframe = self._download_output(remote_id, exit_descriptor)
                artifacts.append(
                    CollectedArtifact(
                        source_path=exit_keyframe,
                        asset_type="storyboard",
                        filename=exit_keyframe.name,
                        content_type=mimetypes.guess_type(exit_keyframe.name)[0] or "image/png",
                        candidate_id=f"flux-exit-{stable_suffix[:18]}-s{shot_number:03d}",
                        shot_number=shot_number,
                        version=asset_version,
                        label="exit_keyframe",
                        notes=(
                            ("Hash-bound reviewed terminal image" if record.get("prepared_frame_sha256", {}).get("exit")
                             else "Locally generated FLUX terminal image")
                            + " supplied to H3 as its last frame. The frozen continuity contract distinguishes "
                            "an outgoing-scene endpoint from a shared match-action boundary."
                        ),
                        generated_utc=str(record.get("submitted_utc") or ""),
                        sound_disposition="unreviewed",
                        provenance_settings=_image_generation_provenance(record, exit_keyframe, "exit"),
                    )
                )
            if record.get("save_character_reference") is True:
                if cached_outputs:
                    reference = cached_outputs["reference"]
                elif record.get("prepared_frames"):
                    reference = self._frozen_frame_artifact(record, "cast", remote_id)
                else:
                    reference_descriptor = _output_descriptor(history, "290", {".png", ".jpg", ".jpeg", ".webp"})
                    if reference_descriptor is None:
                        raise RuntimeError("The first local shot bundle did not save its character lock sheet.")
                    reference = self._download_output(remote_id, reference_descriptor)
                artifacts.append(
                    CollectedArtifact(
                        source_path=reference,
                        asset_type="reference",
                        filename=reference.name,
                        content_type=mimetypes.guess_type(reference.name)[0] or "image/png",
                        candidate_id=f"flux-cast-{stable_suffix}",
                        entity=str(record.get("character_id") or "cast-lock"),
                        version=reference_version,
                        notes=(
                            "Hash-bound reviewed cast reference retained alongside the precomputed H3 shot inputs."
                            if record.get("prepared_frame_sha256", {}).get("cast") else
                            "User-supplied cast lock used as the reference latent for every shot."
                            if record.get("identity_source_image")
                            else "Deterministic local FLUX cast lock used as the reference latent for every shot."
                        ),
                        generated_utc=str(record.get("submitted_utc") or ""),
                        sound_disposition="unreviewed",
                        provenance_settings=_image_generation_provenance(record, reference, "cast"),
                    )
                )
        artifact_notes = (
            f"Pinned {record.get('upscale_model') or 'RealESRGAN x2'} visual enhancement derived from raw H3 candidate "
            f"{record.get('source_candidate_id')}; the exact model-native audio stream was copied "
            "from the raw clip without regeneration. Human motion, identity, and audio review remain required."
            if operation == "upscale"
            else (
                "Raw local MiniMax H3 Base FL2VA output with model-native stereo audio; "
                "kept as the recoverable source master. Continuity, motion, and native audio still require review."
            )
        )
        provenance_settings = {
            "operation": operation,
            "studio_version": record.get("studio_version"),
            "generation_profile": record.get("generation_profile"),
            "generation_dimensions": [
                record.get("source_width", record.get("width")),
                record.get("source_height", record.get("height")),
            ],
            "output_dimensions": [record.get("output_width"), record.get("output_height")],
            "workflow_sha256": record.get("workflow_sha256"),
            "steps": record.get("steps"),
            "sampler": record.get("sampler"),
            "turbo_lora": record.get("turbo_lora"),
            "sigma_shift_video": record.get("sigma_shift_video"),
            "sigma_shift_audio": record.get("sigma_shift_audio"),
            "entry_boundary_id": record.get("entry_boundary_id"),
            "exit_boundary_id": record.get("exit_boundary_id"),
            "continuity_mode": record.get("continuity_mode"),
            "transition_out": record.get("transition_out"),
            "has_exit_keyframe": record.get("has_exit_keyframe") is True,
            "storyboard_prompt_sha256": record.get("storyboard_prompt_sha256"),
            "storyboard_seed": record.get("storyboard_seed"),
            "prepared_frame_sha256": record.get("prepared_frame_sha256", {}),
            "world_prompt_sha256": record.get("world_prompt_sha256"),
            "world_seed": record.get("world_seed"),
            "last_frame_prompt_sha256": record.get("last_frame_prompt_sha256"),
            "last_frame_seed": record.get("last_frame_seed"),
            "seed": record.get("seed"),
            "frame_count": record.get("frame_count"),
            "collected_sha256": record.get("collected_sha256"),
            "collected_media": record.get("collected_media"),
            "decoded_audio_sha256": record.get("decoded_audio_sha256"),
            "source_job_id": record.get("source_job_id"),
            "source_candidate_id": record.get("source_candidate_id"),
            "source_sha256": record.get("source_sha256"),
            "upscale_model": record.get("upscale_model"),
            "upscale_model_sha256": record.get("upscale_model_sha256"),
            "upscale_vae_sha256": record.get("upscale_vae_sha256"),
            "deflicker_strength": record.get("deflicker_strength", 0),
            "fixed_voice_job_id": record.get("fixed_voice_job_id"),
            "fixed_voice_guides": record.get("fixed_voice_guides", []),
            "native_audio_passthrough": record.get("native_audio_passthrough") is True,
            "audio_passthrough_method": record.get("audio_passthrough_method"),
            "character_ids": list(record.get("character_ids") or []),
            "use_identity_reference": record.get("use_identity_reference") is True,
        }
        artifacts.append(
            CollectedArtifact(
                source_path=destination,
                asset_type="video_clip",
                filename=filename,
                content_type=content_type,
                candidate_id=(
                    f"h3-upscaled-{stable_suffix}-s{shot_number:03d}"
                    if operation == "upscale"
                    else candidate_id
                ),
                shot_number=shot_number,
                version=asset_version,
                label="ai_upscaled_delivery" if operation == "upscale" else "raw_h3_master",
                notes=artifact_notes,
                generated_utc=str(record.get("submitted_utc") or ""),
                sound_disposition="unreviewed",
                provenance_settings=provenance_settings,
            )
        )
        if operation == "upscale":
            record["staged_input_removed"] = self._delete_staged_video(record)
        record["cached_outputs"] = {
            "video": {"filename": destination.name, "sha256": _file_sha256(destination)},
            **(
                {
                    "exit_keyframe": {
                        "filename": exit_keyframe.name,
                        "sha256": _file_sha256(exit_keyframe),
                    }
                }
                if str(record.get("stage") or "") == "shot_bundle"
                and record.get("has_exit_keyframe") is True
                else {}
            ),
            **(
                {
                    "storyboard": {
                        "filename": storyboard.name,
                        "sha256": _file_sha256(storyboard),
                    }
                }
                if str(record.get("stage") or "") == "shot_bundle"
                else {}
            ),
            **(
                {
                    "reference": {
                        "filename": reference.name,
                        "sha256": _file_sha256(reference),
                    }
                }
                if str(record.get("stage") or "") == "shot_bundle"
                and record.get("save_character_reference") is True
                else {}
            ),
        }
        record["collection_cache_ready"] = True
        self._write_record(remote_id, record)
        return ProviderCollection(
            output={
                "remote_id": remote_id,
                "provider": self.settings.provider_id,
                "model": self.settings.model,
                "native_audio": True,
                "frame_count": record.get("frame_count"),
                "seed": record.get("seed"),
                "operation": operation,
                "generation_profile": record.get("generation_profile"),
                "generation_dimensions": [record.get("width"), record.get("height")],
                "output_dimensions": [record.get("output_width"), record.get("output_height")],
                "workflow_sha256": record.get("workflow_sha256"),
                "source_job_id": record.get("source_job_id"),
                "source_candidate_id": record.get("source_candidate_id"),
                "source_sha256": record.get("source_sha256"),
                "upscale_model": record.get("upscale_model"),
                "upscale_model_sha256": record.get("upscale_model_sha256"),
                "native_audio_passthrough": record.get("native_audio_passthrough") is True,
                "audio_passthrough_method": record.get("audio_passthrough_method"),
            },
            artifacts=tuple(artifacts),
        )

    def _frozen_frame_artifact(self, record: dict[str, Any], role: str, remote_id: str) -> Path:
        """Preserve reviewed bytes, including metadata, across collection/replay.

        Comfy SaveImage embeds a different workflow in each PNG; its re-encoded
        keyframe is therefore not byte-identical to the reviewed source file.
        """
        source = _prepared_frame_source(self.workspace_root, str(record["project_slug"]), record["prepared_frames"][role])
        destination = confined_workspace_path(self.workspace_root, ".mythoframe", "comfy-h3", "artifacts", remote_id, f"{role}_frozen{source.suffix.lower()}")
        atomic_copy_file(source, destination)
        return destination

    def cancel(self, remote_id: str) -> None:
        _safe_remote_id(remote_id)
        ensure_comfy_running(self.workspace_root)
        record = self._read_record(remote_id)
        active_remote_id = _active_remote_id(record, remote_id)
        queue = _json_request("GET", "/queue", timeout=10.0)
        _position, running = _queue_position(queue, active_remote_id)
        if running:
            _json_request("POST", "/interrupt", {"prompt_id": active_remote_id}, timeout=10.0)
        else:
            _json_request("POST", "/queue", {"delete": [active_remote_id]}, timeout=10.0)
        if str(record.get("operation") or "") == "upscale":
            record["staged_input_removed"] = self._delete_staged_video(record)
            self._write_record(remote_id, record)

    def _upload_image(self, source: Path, idempotency_key: str, *, expected_sha256: str = "") -> str:
        with source.open("rb") as image_file:
            image_bytes = image_file.read(MAX_COMFY_IMAGE_BYTES + 1)
        size = len(image_bytes)
        if size < 1 or size > MAX_COMFY_IMAGE_BYTES:
            raise ValueError("A ComfyUI source image must be between 1 byte and 25 MB.")
        if expected_sha256 and hashlib.sha256(image_bytes).hexdigest() != expected_sha256:
            raise ValueError("Prepared frame bytes changed before upload; no prompt was submitted.")
        suffix = source.suffix.lower() or ".png"
        name = f"mythoframe_{hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]}{suffix}"
        boundary = "----MythoFrame" + secrets.token_hex(16)
        mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        pieces = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n".encode(),
            image_bytes,
            f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\ninput\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n".encode(),
            f"--{boundary}--\r\n".encode(),
        ]
        request = urllib.request.Request(
            f"{COMFY_URL}/upload/image",
            data=b"".join(pieces),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with _LOOPBACK_OPENER.open(request, timeout=120.0) as response:
            payload = json.loads(
                _read_response_bytes(
                    response,
                    MAX_COMFY_UPLOAD_RESPONSE_BYTES,
                    "ComfyUI upload response",
                ).decode("utf-8")
            )
        if not isinstance(payload, dict):
            raise RuntimeError("ComfyUI returned an unexpected upload response.")
        uploaded = str(payload.get("name") or name).strip()
        subfolder = str(payload.get("subfolder") or "").strip().replace("\\", "/")
        return f"{subfolder}/{uploaded}" if subfolder else uploaded

    def _stage_video(self, source: Path, idempotency_key: str) -> str:
        size = source.stat().st_size
        if size < 512 or size > MAX_COMFY_VIDEO_BYTES:
            raise ValueError("A local H3 source video must be between 512 bytes and 500 MB.")
        suffix = source.suffix.lower()
        if suffix not in {".mp4", ".webm", ".mkv", ".mov"}:
            raise ValueError("Local enhancement requires a supported video container.")
        name = f"mythoframe_{hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]}{suffix}"
        destination = confined_workspace_path(
            self.workspace_root,
            *comfy_root(self.workspace_root).relative_to(self.workspace_root).parts,
            "ComfyUI",
            "input",
            name,
        )
        with source.open("rb") as handle:
            atomic_copy_stream(handle, destination)
        if destination.stat().st_size != size:
            destination.unlink(missing_ok=True)
            raise RuntimeError("The video staged for ComfyUI was truncated.")
        return name

    def _delete_staged_video(self, record: dict[str, Any]) -> bool:
        name = str(record.get("staged_name") or "").strip()
        if not name or Path(name).name != name:
            return False
        portable = comfy_profile_root(self.workspace_root, str(record.get("runtime_profile", "")))
        destination = confined_workspace_path(
            self.workspace_root,
            *portable.relative_to(self.workspace_root).parts,
            "ComfyUI",
            "input",
            name,
        )
        if not destination.exists():
            return True
        expected_sha256 = str(record.get("source_sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            return False
        if _file_sha256(destination) != expected_sha256:
            return False
        destination.unlink()
        return True

    def _record_path(self, remote_id: str) -> Path:
        _safe_remote_id(remote_id)
        return confined_workspace_path(
            self.workspace_root,
            ".mythoframe",
            "comfy-h3",
            "jobs",
            f"{remote_id}.json",
        )

    def _write_record(self, remote_id: str, value: dict[str, Any]) -> None:
        path = self._record_path(remote_id)
        value["remote_id"] = remote_id
        value.setdefault("original_remote_id", remote_id)
        with project_lock(self.root):
            atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            idempotency_key = str(value.get("idempotency_key") or "")
            if idempotency_key:
                index_path = self._idempotency_index_path(idempotency_key)
                atomic_write_text(
                    index_path,
                    json.dumps(
                        {"idempotency_key": idempotency_key, "remote_id": remote_id},
                        ensure_ascii=False,
                        indent=2,
                    ) + "\n",
                )

    def _read_record(self, remote_id: str) -> dict[str, Any]:
        path = self._record_path(remote_id)
        if not path.is_file():
            raise KeyError(f"Unknown local H3 job: {remote_id}")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"Invalid local H3 record: {remote_id}")
        return value

    def _download_output(self, remote_id: str, descriptor: dict[str, Any]) -> Path:
        filename = Path(str(descriptor.get("filename") or "")).name
        if not filename:
            raise RuntimeError("ComfyUI returned an output without a safe filename.")
        artifact_root = confined_workspace_path(
            self.workspace_root, ".mythoframe", "comfy-h3", "artifacts", remote_id
        )
        raw_destination = confined_workspace_path(
            self.workspace_root,
            ".mythoframe",
            "comfy-h3",
            "artifacts",
            remote_id,
            filename,
        )
        destination = raw_destination.resolve()
        if not destination.is_relative_to(artifact_root.resolve()):
            raise ValueError("ComfyUI output filename escaped the local artifact cache.")
        maximum = _output_byte_limit(filename)
        if not destination.is_file():
            query = urllib.parse.urlencode(
                {
                    "filename": filename,
                    "subfolder": str(descriptor.get("subfolder") or ""),
                    "type": str(descriptor.get("type") or "output"),
                }
            )
            request = urllib.request.Request(f"{COMFY_URL}/view?{query}")
            with _LOOPBACK_OPENER.open(request, timeout=600.0) as response:
                _reject_oversize_content_length(response, maximum, "ComfyUI artifact")
                atomic_copy_stream(_BoundedReader(response, maximum), destination)
        if destination.stat().st_size > maximum:
            destination.unlink(missing_ok=True)
            raise ValueError("Collected ComfyUI output exceeded its local artifact size limit.")
        if destination.stat().st_size < 512:
            raise RuntimeError("Collected ComfyUI output is unexpectedly small.")
        return destination

    def _cached_collection_paths(
        self,
        remote_id: str,
        record: dict[str, Any],
    ) -> dict[str, Path]:
        artifact_root = confined_workspace_path(
            self.workspace_root, ".mythoframe", "comfy-h3", "artifacts", remote_id
        )
        expected_keys = ["video"]
        if str(record.get("stage") or "") == "shot_bundle":
            expected_keys.append("storyboard")
            if record.get("has_exit_keyframe") is True:
                expected_keys.append("exit_keyframe")
            if record.get("save_character_reference") is True:
                expected_keys.append("reference")
        raw_outputs = record.get("cached_outputs")
        if not isinstance(raw_outputs, dict):
            raw_outputs = {}
            collected = Path(str(record.get("collected_file") or ""))
            expected_video_hash = str(record.get("collected_sha256") or "").lower()
            if (
                collected.is_file()
                and collected.resolve().is_relative_to(artifact_root.resolve())
                and re.fullmatch(r"[0-9a-f]{64}", expected_video_hash)
                and _file_sha256(collected) == expected_video_hash
            ):
                raw_outputs["video"] = {
                    "filename": collected.name,
                    "sha256": expected_video_hash,
                }
                legacy_patterns = {
                    "storyboard": "storyboard_*",
                    "exit_keyframe": "exit_keyframe_*",
                    "reference": "cast_lock_*",
                }
                for key in expected_keys[1:]:
                    matches = [
                        item
                        for item in artifact_root.glob(legacy_patterns[key])
                        if item.is_file()
                        and item.resolve().is_relative_to(artifact_root.resolve())
                        and item.stat().st_size >= 512
                    ]
                    if len(matches) == 1:
                        raw_outputs[key] = {
                            "filename": matches[0].name,
                            "sha256": _file_sha256(matches[0]),
                        }
        paths: dict[str, Path] = {}
        for key in expected_keys:
            item = raw_outputs.get(key)
            if not isinstance(item, dict):
                return {}
            filename = str(item.get("filename") or "").strip()
            digest = str(item.get("sha256") or "").lower()
            if Path(filename).name != filename or not re.fullmatch(r"[0-9a-f]{64}", digest):
                return {}
            candidate = confined_workspace_path(
                self.workspace_root,
                ".mythoframe",
                "comfy-h3",
                "artifacts",
                remote_id,
                filename,
            )
            if (
                not candidate.is_file()
                or not candidate.resolve().is_relative_to(artifact_root.resolve())
                or candidate.stat().st_size < 512
                or _file_sha256(candidate) != digest
            ):
                return {}
            paths[key] = candidate
        return paths

    def _idempotency_index_path(self, idempotency_key: str) -> Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return confined_workspace_path(
            self.workspace_root,
            ".mythoframe",
            "comfy-h3",
            "idempotency",
            f"{digest}.json",
        )

    def _intent_path(self, idempotency_key: str) -> Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return confined_workspace_path(
            self.workspace_root,
            ".mythoframe",
            "comfy-h3",
            "intents",
            f"{digest}.json",
        )

    def _write_intent(self, idempotency_key: str, value: dict[str, Any]) -> None:
        if str(value.get("idempotency_key") or "") != idempotency_key:
            raise ValueError("Local H3 submit intent is not bound to its idempotency key.")
        path = self._intent_path(idempotency_key)
        with project_lock(self.root):
            atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    def _read_intent(self, idempotency_key: str) -> dict[str, Any] | None:
        path = self._intent_path(idempotency_key)
        if not path.is_file():
            return None
        if path_is_link_or_junction(path):
            raise ValueError("Local H3 submit intents cannot be links or reparse points.")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("idempotency_key") != idempotency_key:
            raise ValueError("Local H3 submit intent is invalid.")
        return value

    def _find_remote_for_workflow(self, workflow: dict[str, Any]) -> str:
        expected = _workflow_sha256(workflow)
        queue = _json_request("GET", "/queue", timeout=15.0)
        # Search the complete history. The JSON transport remains size-bounded;
        # if full history cannot be read, reconciliation fails instead of
        # silently treating a truncated window as proof of absence.
        history = _json_request("GET", "/history", timeout=30.0)
        matches: set[str] = set()
        for key in ("queue_running", "queue_pending"):
            entries = queue.get(key, [])
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, list) or len(entry) < 3 or not isinstance(entry[2], dict):
                    continue
                if _workflow_sha256(entry[2]) == expected:
                    candidate = str(entry[1] or "").strip()
                    _safe_remote_id(candidate)
                    matches.add(candidate)
        for candidate, entry in history.items():
            if not isinstance(entry, dict):
                continue
            prompt = entry.get("prompt")
            if (
                isinstance(prompt, list)
                and len(prompt) >= 3
                and isinstance(prompt[2], dict)
                and _workflow_sha256(prompt[2]) == expected
            ):
                remote_id = str(candidate or prompt[1] or "").strip()
                _safe_remote_id(remote_id)
                matches.add(remote_id)
        if len(matches) > 1:
            raise RuntimeError(
                "ComfyUI reported more than one prompt for the exact durable workflow; "
                "automatic reconciliation is ambiguous."
            )
        return next(iter(matches), "")

    def _find_record_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        index = self._idempotency_index_path(idempotency_key)
        if index.is_file():
            if path_is_link_or_junction(index):
                raise ValueError("Local H3 idempotency indexes cannot be links or reparse points.")
            value = json.loads(index.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("idempotency_key") != idempotency_key:
                raise ValueError("Local H3 idempotency index is invalid.")
            remote_id = str(value.get("remote_id") or "")
            return self._read_record(remote_id)
        jobs = confined_workspace_path(
            self.workspace_root, ".mythoframe", "comfy-h3", "jobs"
        )
        if not jobs.is_dir():
            return None
        for path in jobs.glob("*.json"):
            if path_is_link_or_junction(path):
                raise ValueError("Local H3 durable records cannot be links or reparse points.")
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and value.get("idempotency_key") == idempotency_key:
                return value
        return None

    def _preflight_node_types(self, workflow: dict[str, dict[str, Any]]) -> None:
        required = {
            str(node.get("class_type") or "")
            for node in workflow.values()
            if isinstance(node, dict) and node.get("class_type")
        }
        missing: list[str] = []
        for node_type in sorted(required - self._verified_node_types):
            payload = _json_request(
                "GET",
                f"/object_info/{urllib.parse.quote(node_type, safe='')}",
                timeout=30.0,
            )
            if node_type not in payload:
                missing.append(node_type)
            else:
                self._verified_node_types.add(node_type)
                node_schema = payload.get(node_type)
                if isinstance(node_schema, dict):
                    self._node_schemas[node_type] = node_schema
        if missing:
            raise RuntimeError(
                "ComfyUI is missing required local H3 node types: " + ", ".join(missing)
            )
        invalid: list[str] = []
        for node_id, node in workflow.items():
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("class_type") or "")
            schema = self._node_schemas.get(node_type, {})
            input_schema = schema.get("input", {}) if isinstance(schema, dict) else {}
            required_inputs = input_schema.get("required", {}) if isinstance(input_schema, dict) else {}
            provided = node.get("inputs", {})
            if not isinstance(required_inputs, dict) or not isinstance(provided, dict):
                continue
            absent = []
            for name, declaration in required_inputs.items():
                if name in provided:
                    continue
                # V3 autogrow containers are flattened by Comfy's API, e.g.
                # images.image_1. The container itself is not a socket. A zero
                # minimum also allows a text-only graph with no child sockets.
                if isinstance(declaration, (list, tuple)) and declaration and declaration[0] == "COMFY_AUTOGROW_V3":
                    options = declaration[1] if len(declaration) > 1 and isinstance(declaration[1], dict) else {}
                    template = options.get("template", {})
                    minimum = template.get("min", 0) if isinstance(template, dict) else 0
                    children = [key for key in provided if key.startswith(name + ".")]
                    if type(minimum) is int and len(children) >= minimum:
                        continue
                absent.append(name)
            absent.sort()
            if absent:
                invalid.append(f"{node_id}:{node_type} missing {', '.join(absent)}")
        if invalid:
            raise RuntimeError(
                "The local H3 workflow does not match the installed ComfyUI node schema: "
                + "; ".join(invalid)
            )

    def _handle_missing_prompt(
        self,
        original_remote_id: str,
        record: dict[str, Any],
    ) -> ProviderPoll:
        observations = int(record.get("missing_observations") or 0) + 1
        record["missing_observations"] = observations
        if observations < 3:
            self._write_record(original_remote_id, record)
            return ProviderPoll(
                "pending",
                0.1,
                f"Waiting for ComfyUI execution history ({observations}/3).",
            )
        record["automatic_resubmission_blocked"] = True
        self._write_record(original_remote_id, record)
        return ProviderPoll(
            "failed",
            message=(
                "The H3 prompt is absent from both complete ComfyUI history and the live queue. "
                "Automatic replay is blocked to prevent duplicate compute; retry as a fresh explicit task."
            ),
            metadata={"automatic_resubmission_blocked": True},
        )


def h3_api_workflow(
    *,
    prompt: str,
    width: int,
    height: int,
    length: int,
    seed: int,
    filename_prefix: str,
    steps: int = 20,
    sampler: str = "res_multistep",
    turbo_lora: str = "",
    sigma_shift_video: float = 0.0,
    sigma_shift_audio: float = 0.0,
    context_windows: dict | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the flattened API form of Comfy's official H3 FL2VA workflow."""

    workflow: dict[str, dict[str, Any]] = {
        "6": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": H3_MODELS["diffusion_models"],
                "weight_dtype": "default",
            },
        },
        "13": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": H3_MODELS["text_encoders"],
                "type": "minimax",
                "device": "default",
            },
        },
        "11": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": H3_MODELS["vae_video"]},
        },
        "24": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": H3_MODELS["vae_audio"]},
        },
        "104": {
            "class_type": "MiniMaxH3ImageToVideo",
            "inputs": {
                "clip": ["13", 0],
                "vae": ["11", 0],
                "prompt": prompt,
                "width": width,
                "height": height,
                "length": length,
            },
        },
        "15": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "16": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["6", 0], "conditioning": ["104", 0]},
        },
        "17": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": sampler}},
        "9": {
            "class_type": "BasicScheduler",
            "inputs": {
                "model": ["6", 0],
                "scheduler": "simple",
                "steps": steps,
                "denoise": 1.0,
            },
        },
        "14": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["15", 0],
                "guider": ["16", 0],
                "sampler": ["17", 0],
                "sigmas": ["9", 0],
                "latent_image": ["104", 1],
            },
        },
        "10": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["14", 0], "vae": ["11", 0]},
        },
        "23": {
            "class_type": "VAEDecodeAudio",
            "inputs": {"samples": ["14", 0], "vae": ["24", 0]},
        },
        "91": {
            "class_type": "CreateVideo",
            "inputs": {"images": ["10", 0], "audio": ["23", 0], "fps": 24.0, "bit_depth": 8},
        },
        "92": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["91", 0],
                "filename_prefix": filename_prefix,
                "format": "auto",
                # DynamicCombo API inputs are flattened: the selected option
                # is the scalar key. Comfy reconstructs {"codec": "auto"}
                # for SaveVideo.execute(). Passing that dict directly makes
                # the dynamic input disappear during execution.
                "codec": "auto",
            },
        },
    }
    if turbo_lora:
        workflow["122"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["6", 0],
                "lora_name": turbo_lora,
                "strength_model": 1.0,
            },
        }
        workflow["123"] = {
            "class_type": "MiniMaxH3SigmaShift",
            "inputs": {
                "model": ["122", 0],
                "shift_video": sigma_shift_video,
                "shift_audio": sigma_shift_audio,
            },
        }
        workflow["16"]["inputs"]["model"] = ["123", 0]
        workflow["9"]["inputs"]["model"] = ["123", 0]
    if context_windows is not None:
        from mythoframe.h3_context import apply_context_windows
        workflow = apply_context_windows(workflow, length, context_windows)
    return workflow


def upscale_api_workflow(
    *,
    input_name: str,
    upscale_model: str,
    output_width: int,
    output_height: int,
    filename_prefix: str,
) -> dict[str, dict[str, Any]]:
    """Enhance frames only; native H3 audio is stream-copied after collection."""

    workflow = {
        "80": {"class_type": "LoadVideo", "inputs": {"file": input_name}},
        "81": {"class_type": "GetVideoComponents", "inputs": {"video": ["80", 0]}},
        "93": {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": upscale_model},
        },
        "94": {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {"upscale_model": ["93", 0], "image": ["81", 0]},
        },
        "95": {
            "class_type": "ImageScale",
            "inputs": {
                "image": ["94", 0],
                "upscale_method": "lanczos",
                "width": output_width,
                "height": output_height,
                "crop": "center",
            },
        },
        "91": {
            "class_type": "CreateVideo",
            "inputs": {
                "images": ["95", 0],
                "fps": ["81", 2],
                "bit_depth": ["81", 3],
            },
        },
        "92": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["91", 0],
                "filename_prefix": filename_prefix,
                "format": "auto",
                "codec": "auto",
            },
        },
    }
    if upscale_model == UPSCALE_MODELS["relay_x2"]:
        from mythoframe.video_finishing import apply_relay_x2
        workflow = apply_relay_x2(workflow)
    elif upscale_model != UPSCALE_MODELS["realesrgan_x2"]:
        raise ValueError("Unsupported visual enhancement model")
    return workflow


def _prepared_frame_source(workspace_root: Path, slug: str, value: Any) -> Path:
    if not isinstance(value, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256") or "")):
        raise ValueError("Every prepared frame requires a path and frozen SHA-256.")
    source = _project_source_image(workspace_root, slug, str(value.get("path") or ""))
    if _file_sha256(source) != value["sha256"]:
        raise ValueError("Prepared frame changed after visual preflight; review and queue a fresh job.")
    return source


def prepared_frame_nodes(names: dict[str, str], width: int, height: int, prefix: str) -> dict[str, Any]:
    """Reuse exact precomputed pixels and retain the normal bundle outputs."""
    nodes: dict[str, Any] = {}
    for role, load_id, save_id, scale_id, label in (
        ("entry", "233", "291", "234", "storyboard"),
        ("exit", "278", "292", "254", "exit_keyframe"),
        ("cast", "212", "290", "", "cast_lock"),
    ):
        if role not in names:
            continue
        nodes[load_id] = {"class_type": "LoadImage", "inputs": {"image": names[role]}}
        nodes[save_id] = {
            "class_type": "SaveImage",
            "inputs": {"images": [load_id, 0], "filename_prefix": f"{prefix}/{label}"},
        }
        if scale_id:
            nodes[scale_id] = {
                "class_type": "ImageScale",
                "inputs": {"image": [load_id, 0], "upscale_method": "lanczos", "width": width, "height": height, "crop": "center"},
            }
    return nodes


def flux_consistent_first_frame_nodes(
    *,
    identity_prompt: str,
    storyboard_prompt: str,
    width: int,
    height: int,
    h3_width: int | None = None,
    h3_height: int | None = None,
    identity_seed: int,
    shot_seed: int,
    filename_prefix: str,
    save_character_reference: bool,
    identity_image_name: str = "",
    use_identity_reference: bool = True,
    last_frame_prompt: str = "",
    world_prompt: str = "",
    last_frame_seed: int = 0,
    world_seed: int = 0,
    image_model: str = "flux3",
) -> dict[str, dict[str, Any]]:
    """Create one deterministic cast lock, then reference-edit it into a shot frame."""

    if image_model not in {"flux3", "flux2"}:
        raise ValueError("Unknown local image model")
    models = FLUX_MODELS if image_model == "flux3" else LEGACY_FLUX_MODELS
    def schedule():
        if image_model == "flux2":
            return {"class_type": "Flux2Scheduler", "inputs": {"steps": 4, "width": width, "height": height}}
        return {"class_type": "BasicScheduler", "inputs": {"model": ["200", 0], "scheduler": "simple", "steps": 16, "denoise": 1.0}}

    if world_prompt:
        reference_roles = (
            "Use image 1 only for the character identity and clothing. Use image 2 for the empty environment. "
            if use_identity_reference else "Use image 1 for the empty environment. "
        )
        reference_roles += (
            "Recompose the camera to the requested shot while preserving the set geometry. "
            "Use correct scale and occlusion, with feet supported by the walkable ground when standing or running. "
        )
        storyboard_prompt = reference_roles + storyboard_prompt
        if last_frame_prompt:
            last_frame_prompt = reference_roles + last_frame_prompt
    nodes: dict[str, dict[str, Any]] = {
        "200": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": models["diffusion_models"], "weight_dtype": "default"},
        },
        "201": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": models["text_encoders"], "type": image_model, "device": "default"},
        },
        "202": {"class_type": "VAELoader", "inputs": {"vae_name": models["vae"]}},
        "220": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["201", 0], "text": storyboard_prompt}},
        "221": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["220", 0]}},
        "225": {
            "class_type": "CFGGuider",
            "inputs": {"model": ["200", 0], "positive": ["220", 0], "negative": ["221", 0], "cfg": 1.0},
        },
        "226": {"class_type": "RandomNoise", "inputs": {"noise_seed": shot_seed}},
        "227": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "228": schedule(),
        "229": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "232": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["226", 0], "guider": ["225", 0], "sampler": ["227", 0],
                "sigmas": ["228", 0], "latent_image": ["229", 0],
            },
        },
        "233": {"class_type": "VAEDecode", "inputs": {"samples": ["232", 0], "vae": ["202", 0]}},
        "291": {
            "class_type": "SaveImage",
            "inputs": {"images": ["233", 0], "filename_prefix": f"{filename_prefix}/storyboard"},
        },
    }
    identity_pixels: list[Any] | None = None
    if use_identity_reference or save_character_reference:
        if identity_image_name:
            nodes["212"] = {
                "class_type": "LoadImage",
                "inputs": {"image": identity_image_name},
            }
            identity_pixels = ["212", 0]
        else:
            nodes.update(
                {
                "203": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["201", 0], "text": identity_prompt}},
                "204": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["203", 0]}},
                "205": {
                    "class_type": "CFGGuider",
                    "inputs": {"model": ["200", 0], "positive": ["203", 0], "negative": ["204", 0], "cfg": 1.0},
                },
                "206": {"class_type": "RandomNoise", "inputs": {"noise_seed": identity_seed}},
                "207": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
                "208": schedule(),
                "209": {
                    "class_type": "EmptyFlux2LatentImage",
                    "inputs": {"width": width, "height": height, "batch_size": 1},
                },
                "210": {
                    "class_type": "SamplerCustomAdvanced",
                    "inputs": {
                        "noise": ["206", 0], "guider": ["205", 0], "sampler": ["207", 0],
                        "sigmas": ["208", 0], "latent_image": ["209", 0],
                    },
                },
                "211": {"class_type": "VAEDecode", "inputs": {"samples": ["210", 0], "vae": ["202", 0]}},
                }
            )
            identity_pixels = ["211", 0]
        nodes["213"] = {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {
                "image": identity_pixels,
                "upscale_method": "lanczos",
                "megapixels": 1.0,
                "resolution_steps": 1,
            },
        }
    if use_identity_reference:
        if identity_pixels is None:
            raise ValueError("Identity reference pixels are required for a cast-bearing shot.")
        nodes.update(
            {
                "222": {"class_type": "VAEEncode", "inputs": {"pixels": ["213", 0], "vae": ["202", 0]}},
                "223": {"class_type": "ReferenceLatent", "inputs": {"conditioning": ["220", 0], "latent": ["222", 0]}},
                "224": {"class_type": "ReferenceLatent", "inputs": {"conditioning": ["221", 0], "latent": ["222", 0]}},
            }
        )
        nodes["225"]["inputs"].update({"positive": ["223", 0], "negative": ["224", 0]})
    if world_prompt:
        nodes.update(
            {
                "240": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["201", 0], "text": world_prompt}},
                "241": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["240", 0]}},
                "242": {
                    "class_type": "CFGGuider",
                    "inputs": {"model": ["200", 0], "positive": ["240", 0], "negative": ["241", 0], "cfg": 1.0},
                },
                "243": {"class_type": "RandomNoise", "inputs": {"noise_seed": world_seed}},
                "244": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
                "245": schedule(),
                "246": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
                "247": {
                    "class_type": "SamplerCustomAdvanced",
                    "inputs": {
                        "noise": ["243", 0], "guider": ["242", 0], "sampler": ["244", 0],
                        "sigmas": ["245", 0], "latent_image": ["246", 0],
                    },
                },
                "248": {"class_type": "VAEDecode", "inputs": {"samples": ["247", 0], "vae": ["202", 0]}},
                "249": {
                    "class_type": "ImageScaleToTotalPixels",
                    "inputs": {"image": ["248", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 1},
                },
                "260": {"class_type": "VAEEncode", "inputs": {"pixels": ["249", 0], "vae": ["202", 0]}},
                "261": {"class_type": "ReferenceLatent", "inputs": {"conditioning": nodes["225"]["inputs"]["positive"], "latent": ["260", 0]}},
                "262": {"class_type": "ReferenceLatent", "inputs": {"conditioning": nodes["225"]["inputs"]["negative"], "latent": ["260", 0]}},
            }
        )
        nodes["225"]["inputs"].update({"positive": ["261", 0], "negative": ["262", 0]})
    nodes["234"] = {
        "class_type": "ImageScale",
        "inputs": {
            "image": ["233", 0],
            "upscale_method": "lanczos",
            "width": int(h3_width or width),
            "height": int(h3_height or height),
            "crop": "center",
        },
    }
    if last_frame_prompt:
        positive: list[Any] = ["270", 0]
        negative: list[Any] = ["271", 0]
        nodes.update(
            {
                "270": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["201", 0], "text": last_frame_prompt}},
                "271": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["270", 0]}},
            }
        )
        if use_identity_reference:
            nodes["280"] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": positive, "latent": ["222", 0]}}
            nodes["281"] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": negative, "latent": ["222", 0]}}
            positive, negative = ["280", 0], ["281", 0]
        if world_prompt:
            nodes["282"] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": positive, "latent": ["260", 0]}}
            nodes["283"] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": negative, "latent": ["260", 0]}}
            positive, negative = ["282", 0], ["283", 0]
        nodes.update(
            {
                "272": {"class_type": "RandomNoise", "inputs": {"noise_seed": last_frame_seed}},
                "273": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
                "274": schedule(),
                "275": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
                "276": {"class_type": "CFGGuider", "inputs": {"model": ["200", 0], "positive": positive, "negative": negative, "cfg": 1.0}},
                "277": {
                    "class_type": "SamplerCustomAdvanced",
                    "inputs": {
                        "noise": ["272", 0], "guider": ["276", 0], "sampler": ["273", 0],
                        "sigmas": ["274", 0], "latent_image": ["275", 0],
                    },
                },
                "278": {"class_type": "VAEDecode", "inputs": {"samples": ["277", 0], "vae": ["202", 0]}},
                "254": {
                    "class_type": "ImageScale",
                    "inputs": {
                        "image": ["278", 0], "upscale_method": "lanczos",
                        "width": int(h3_width or width), "height": int(h3_height or height), "crop": "center",
                    },
                },
                "292": {
                    "class_type": "SaveImage",
                    "inputs": {"images": ["278", 0], "filename_prefix": f"{filename_prefix}/exit_keyframe"},
                },
            }
        )
    if save_character_reference:
        if identity_pixels is None:
            raise ValueError("A saved character reference requires identity pixels.")
        nodes["290"] = {
            "class_type": "SaveImage",
            "inputs": {"images": identity_pixels, "filename_prefix": f"{filename_prefix}/cast_lock"},
        }
    return nodes


def aligned_frame_count(duration_seconds: float) -> int:
    frames = max(5, round(duration_seconds * 24))
    while frames % 17 != 5:
        frames += 1
    return frames


def h3_image_prompt(
    prompt: str,
    *,
    has_last_frame: bool = False,
    frame_count: int | None = None,
) -> str:
    """Return the publisher-specified I2VA or FL2VA reference alignment header."""

    cleaned = prompt.strip()
    structured_prefixes = (
        "For the target video, at 0.00 seconds",
        "How the reference pictures align with the target video",
    )
    if cleaned.startswith(structured_prefixes):
        _first, _separator, remainder = cleaned.partition("\n")
        cleaned = remainder.lstrip("\r\n")
    if has_last_frame:
        if not isinstance(frame_count, int) or frame_count <= 0:
            raise ValueError("A last-frame H3 prompt requires the aligned frame count.")
        preamble = (
            "How the reference pictures align with the target video — "
            "Picture 1 (from Shot 1) aligns with the 0.00-second mark of the target video; "
            f"Picture 2 (from Shot 1) aligns with the {frame_count / 24:.2f}-second mark "
            "of the target video."
        )
    else:
        preamble = (
            "For the target video, at 0.00 seconds into the target video, "
            "<Picture 1> (from [Shot 1]) is fully referenced."
        )
    if cleaned.startswith("integrated_multimodal_description:"):
        return f"{preamble}\n\n{cleaned}"
    return f"{preamble}\n\nintegrated_multimodal_description: [Shot 1] {cleaned}"


def _history(remote_id: str) -> dict[str, Any]:
    payload = _json_request("GET", f"/history/{urllib.parse.quote(remote_id)}", timeout=15.0)
    value = payload.get(remote_id)
    return value if isinstance(value, dict) else {}


def _output_descriptor(
    history: dict[str, Any],
    node_id: str,
    extensions: set[str],
) -> dict[str, Any] | None:
    outputs = history.get("outputs", {})
    if not isinstance(outputs, dict):
        return None
    output = outputs.get(node_id, {})
    candidates: list[dict[str, Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            filename = str(value.get("filename") or "")
            if filename and Path(filename).suffix.lower() in extensions:
                candidates.append(value)
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(output)
    return candidates[-1] if candidates else None


def _queue_position(queue: dict[str, Any], remote_id: str) -> tuple[int | None, bool]:
    for key, running in (("queue_running", True), ("queue_pending", False)):
        values = queue.get(key, [])
        if not isinstance(values, list):
            continue
        for index, item in enumerate(values):
            if isinstance(item, list) and len(item) > 1 and str(item[1]) == remote_id:
                return index, running
    return None, False


def _execution_error(messages: Any) -> str:
    if not isinstance(messages, list):
        return ""
    for item in reversed(messages):
        if not isinstance(item, list) or len(item) != 2 or item[0] != "execution_error":
            continue
        detail = item[1]
        if isinstance(detail, dict):
            return str(detail.get("exception_message") or detail.get("exception_type") or "H3 execution failed.")
    return ""


def _json_request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float,
) -> dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{COMFY_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=method,
    )
    try:
        with _LOOPBACK_OPENER.open(request, timeout=timeout) as response:
            raw = _read_response_bytes(
                response, MAX_COMFY_JSON_BYTES, "ComfyUI JSON response"
            ).decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read(3001).decode("utf-8", errors="replace")[:3000]
        raise RuntimeError(f"ComfyUI HTTP {exc.code}: {detail}") from exc
    value = json.loads(raw) if raw else {}
    if not isinstance(value, dict):
        raise RuntimeError("ComfyUI returned an unexpected non-object response.")
    return value


def _project_source_image(workspace_root: Path, slug: str, relative: str) -> Path:
    return _project_source_file(workspace_root, slug, relative, label="H3 source_image")


def _project_source_file(
    workspace_root: Path,
    slug: str,
    relative: str,
    *,
    label: str,
) -> Path:
    project = project_dir(workspace_root, slug)
    raw = project / relative.replace("\\", "/")
    try:
        lexical_relative = raw.relative_to(project)
    except ValueError as exc:
        raise FileNotFoundError(f"{label} must be project-relative.") from exc
    current = project
    for part in lexical_relative.parts:
        current /= part
        if path_is_link_or_junction(current):
            raise ValueError(f"{label} cannot pass through a symlink, junction, or reparse point.")
    source = raw.resolve()
    if not source.is_relative_to(project.resolve()) or not source.is_file():
        raise FileNotFoundError(f"{label} must be an existing file inside the project.")
    return source


def _source_video_for_job(
    workspace_root: Path,
    slug: str,
    source_job_id: str,
    shot_number: int,
) -> tuple[Path, str]:
    job = JobStore(workspace_root).get_job(source_job_id)
    if (
        job.project_slug != slug
        or job.provider != H3_PROVIDER_ID
        or job.state != "succeeded"
        or int(job.shot_number or 0) != shot_number
        or str(job.input.get("operation") or "generate") != "generate"
    ):
        raise ValueError("The enhancement source must be this shot's succeeded raw H3 job.")
    project = project_dir(workspace_root, slug)
    matches = [
        candidate
        for candidate in load_asset_manifest(project).get("candidates", [])
        if isinstance(candidate, dict)
        and candidate.get("asset_type") == "video_clip"
        and int(candidate.get("shot_number") or 0) == shot_number
        and isinstance(candidate.get("provenance"), dict)
        and str(candidate["provenance"].get("job_id") or "") == source_job_id
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"Enhancement expected exactly one raw H3 video for source job {source_job_id}; "
            f"found {len(matches)}."
        )
    candidate = matches[0]
    source = _project_source_file(
        workspace_root,
        slug,
        str(candidate.get("path") or ""),
        label="raw H3 source video",
    )
    media = candidate.get("media") if isinstance(candidate.get("media"), dict) else {}
    expected_hash = str(media.get("sha256") or "")
    if not expected_hash or _file_sha256(source) != expected_hash:
        raise ValueError("The raw H3 source video no longer matches its manifest hash.")
    return source, str(candidate.get("candidate_id") or "")


def _image_generation_provenance(record: dict[str, Any], source: Path, role: str) -> dict[str, Any]:
    """Retain the frozen image/continuity contract, never the video media hash.

    The enclosing provider is H3, but a reviewed PNG may originate elsewhere.
    Keep its source category explicit without inventing a model attribution.
    These fields also survive cached collection after Comfy has restarted.
    """
    settings = {key: record.get(key) for key in (
        "studio_version", "generation_profile", "workflow_sha256",
        "entry_boundary_id", "exit_boundary_id", "continuity_mode", "transition_out",
        "storyboard_prompt_sha256", "storyboard_seed", "world_prompt_sha256", "world_seed",
        "last_frame_prompt_sha256", "last_frame_seed", "identity_prompt_sha256", "identity_seed",
    )}
    prepared_hashes = dict(record.get("prepared_frame_sha256") or {})
    frame = (record.get("prepared_frames") or {}).get(role, {})
    settings.update(
        has_exit_keyframe=record.get("has_exit_keyframe") is True,
        prepared_frame_sha256=prepared_hashes,
        character_ids=list(record.get("character_ids") or []),
        use_identity_reference=record.get("use_identity_reference") is True,
        image_role=role,
        image_sha256=_file_sha256(source),
        image_origin=("prepared_reviewed_frame" if prepared_hashes.get(role) else
                      "supplied_cast_reference" if role == "cast" and record.get("identity_source_image") else
                      "local_flux_generation"),
        image_source_path=(str(frame.get("path") or "") if prepared_hashes.get(role) else
                           str(record.get("identity_source_image") or "") if role == "cast" else ""),
    )
    return settings


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _remux_source_audio(project: Path, enhanced_video: Path, raw_video: Path) -> Path:
    from mythoframe.renderer import find_ffmpeg

    ffmpeg = find_ffmpeg(project)
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to preserve the raw H3 native-audio stream.")
    final = enhanced_video.with_name(f"{enhanced_video.stem}-native-audio.mp4")
    temporary = final.with_name(f".{final.stem}.remuxing{final.suffix}")
    temporary.unlink(missing_ok=True)
    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(enhanced_video),
        "-i",
        str(raw_video),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        str(temporary),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if completed.returncode != 0 or not temporary.is_file():
            raise RuntimeError(
                "FFmpeg could not stream-copy native H3 audio into the enhanced clip: "
                + (completed.stderr or completed.stdout)[-1600:]
            )
        os.replace(temporary, final)
    finally:
        temporary.unlink(missing_ok=True)
    return final


def _decoded_audio_sha256(project: Path, video: Path) -> str:
    from mythoframe.renderer import find_ffmpeg

    ffmpeg = find_ffmpeg(project)
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to verify the local H3 audio stream.")
    completed = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(video),
            "-map",
            "0:a:0",
            "-f",
            "hash",
            "-hash",
            "sha256",
            "-c:a",
            "pcm_s16le",
            "-",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    marker = "SHA256="
    if completed.returncode != 0 or marker not in completed.stdout:
        raise RuntimeError(
            "Could not decode the local H3 audio for integrity verification: "
            + (completed.stderr or completed.stdout)[-1200:]
        )
    return completed.stdout.strip().split(marker, 1)[1].strip().lower()


def _active_remote_id(record: dict[str, Any], original_remote_id: str) -> str:
    value = str(record.get("active_remote_id") or original_remote_id).strip()
    _safe_remote_id(value)
    return value


def _workflow_sha256(workflow: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(workflow, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _output_byte_limit(filename: str) -> int:
    if Path(filename).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        return MAX_COMFY_IMAGE_BYTES
    return MAX_COMFY_VIDEO_BYTES


def _reject_oversize_content_length(response: Any, maximum: int, label: str) -> None:
    raw = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
    if raw in (None, ""):
        return
    try:
        length = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{label} returned an invalid Content-Length.") from exc
    if length < 0 or length > maximum:
        raise ValueError(f"{label} exceeds the {maximum}-byte local limit.")


def _read_response_bytes(response: Any, maximum: int, label: str) -> bytes:
    _reject_oversize_content_length(response, maximum, label)
    data = response.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f"{label} exceeds the {maximum}-byte local limit.")
    return data


class _BoundedReader:
    """Binary response wrapper that fails before a streamed artifact exceeds its cap."""

    def __init__(self, source: Any, maximum: int) -> None:
        self.source = source
        self.remaining = maximum

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            if self.source.read(1):
                raise ValueError("Collected ComfyUI output exceeded its local artifact size limit.")
            return b""
        unlimited = size is None or size < 0
        requested = self.remaining + 1 if unlimited else min(size, self.remaining)
        data = self.source.read(requested)
        if len(data) > self.remaining:
            raise ValueError("Collected ComfyUI output exceeded its local artifact size limit.")
        self.remaining -= len(data)
        return data


def _safe_remote_id(value: str) -> str:
    if not value or len(value) > 100 or any(char not in "0123456789abcdefABCDEF-" for char in value):
        raise ValueError("Invalid ComfyUI prompt id.")
    return value


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive integer.") from exc
    if number < 1:
        raise ValueError(f"{field} must be a positive integer.")
    return number


def _bounded_text(value: Any, field: str, maximum: int) -> str:
    text = str(value or "").strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field} must contain between 1 and {maximum} characters.")
    return text


def _dimensions(width: Any, height: Any) -> tuple[int, int]:
    w = int(width or 1344)
    h = int(height or 768)
    allowed = {
        (736, 416),
        (416, 736),
        (544, 544),
        (960, 544),
        (544, 960),
        (704, 704),
        (1344, 768),
        (768, 1344),
        (768, 768),
    }
    if (w, h) not in allowed:
        raise ValueError("H3 dimensions do not match a pinned local generation profile.")
    return w, h


def _generation_tuple(
    profile: Any,
    source_width: int,
    source_height: int,
    output_width: int,
    output_height: int,
    *,
    allow_raw_output: bool = False,
) -> tuple[str, str]:
    normalized = str(profile or "legacy_native").strip().lower()
    profiles = {
        "fast": {
            "16:9": ((736, 416), (1920, 1080)),
            "9:16": ((416, 736), (1080, 1920)),
            "1:1": ((544, 544), (1080, 1080)),
        },
        "balanced": {
            "16:9": ((960, 544), (1920, 1080)),
            "9:16": ((544, 960), (1080, 1920)),
            "1:1": ((704, 704), (1080, 1080)),
        },
        "turbo": {
            "16:9": ((960, 544), (1920, 1080)),
            "9:16": ((544, 960), (1080, 1920)),
            "1:1": ((704, 704), (1080, 1080)),
        },
        "quality": {
            "16:9": ((1344, 768), (1920, 1080)),
            "9:16": ((768, 1344), (1080, 1920)),
            "1:1": ((768, 768), (1080, 1080)),
        },
        "legacy_native": {
            "16:9": ((1344, 768), (1344, 768)),
            "9:16": ((768, 1344), (768, 1344)),
            "1:1": ((768, 768), (768, 768)),
        },
    }
    choices = profiles.get(normalized)
    if choices is None:
        raise ValueError("Unknown frozen local generation profile.")
    source = (source_width, source_height)
    output = (output_width, output_height)
    for aspect, (expected_source, expected_output) in choices.items():
        if source != expected_source:
            continue
        if output == expected_output or (allow_raw_output and output == expected_source):
            return normalized, aspect
    raise ValueError("Generation profile, source dimensions, and delivery dimensions do not match.")


def _reference_dimensions(width: int, height: int) -> tuple[int, int]:
    if width == height:
        return 768, 768
    return (1344, 768) if width > height else (768, 1344)


def _duration(value: Any) -> float:
    try:
        duration = float(value or 5.0)
    except (TypeError, ValueError) as exc:
        raise ValueError("H3 duration must be a number.") from exc
    if duration < 4.0 or duration > 15.0:
        raise ValueError("H3 duration must be between 4 and 15 seconds.")
    return duration


def _seed(value: Any, idempotency_key: str) -> int:
    if value not in (None, ""):
        seed = int(value)
        if seed < 0 or seed > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("H3 seed is outside the supported range.")
        return seed
    return int.from_bytes(hashlib.sha256(idempotency_key.encode("utf-8")).digest()[:8], "big")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
