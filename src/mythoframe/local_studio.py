"""One-click local planning and shot-bundle queueing."""

from __future__ import annotations

import csv
import base64
import binascii
import hashlib
import json
import math
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from io import StringIO
from io import BytesIO
from pathlib import Path
from typing import Any

from mythoframe.jobs import Job, JobStore, make_idempotency_key
from mythoframe.codex_director import CODEX_DIRECTOR_MODEL, CODEX_DIRECTOR_EFFORT
from mythoframe.bonsai_director import BONSAI_PROVIDER, BONSAI_MODEL
from mythoframe.local_runtime import (
    COMFY_RELAY_PROFILES,
    OLLAMA_MODEL,
    OLLAMA_URL,
    UPSCALE_MODELS,
    require_ollama_model,
    require_h3_turbo_models,
    comfy_profile,
)
from mythoframe.media import load_asset_manifest
from mythoframe.media import import_asset, set_asset_status
from mythoframe.project import ProjectSpec, init_project, project_dir, slugify, validate_project
from mythoframe.release_readiness import local_generation_permitted as source_rights_cleared
from mythoframe.schemas import CSV_REQUIRED_HEADERS
from mythoframe.storage import atomic_write_bytes, atomic_write_text, project_lock
from mythoframe.uploads import stage_upload


LOCAL_PLAN_PROVIDER = "local_ollama"
PLAN_PROVIDERS = {LOCAL_PLAN_PROVIDER, "codex_director", BONSAI_PROVIDER}


def planning_model(payload: dict[str, Any]) -> str:
    if payload.get("planner_provider") == "codex_director":
        return payload.get("director_config", {}).get("model", CODEX_DIRECTOR_MODEL)
    return BONSAI_MODEL if payload.get("planner_provider") == BONSAI_PROVIDER else OLLAMA_MODEL


LOCAL_PLAN_KIND = "local:plan_and_queue"
LOCAL_PREVIEW_KIND = "local:assemble_preview"
LOCAL_H3_PROVIDER = "local_minimax_h3"
LOCAL_STUDIO_VERSION = 3
MAX_OLLAMA_RESPONSE_BYTES = 8 * 1024 * 1024

LOCAL_GENERATION_PROFILES: dict[str, dict[str, Any]] = {
    "turbo": {
        "label": "Official H3 Turbo preview",
        "generation_dimensions": {
            "16:9": (960, 544),
            "9:16": (544, 960),
            "1:1": (704, 704),
        },
        "steps": 8,
        "sampler": "euler",
        "sigma_shift_video": 12.0,
        "sigma_shift_audio": 3.0,
        "turbo_lora": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
        "experimental": True,
    },
    "fast": {
        "label": "Fast draft",
        "generation_dimensions": {
            "16:9": (736, 416),
            "9:16": (416, 736),
            "1:1": (544, 544),
        },
        "steps": 20,
        "sampler": "res_multistep",
    },
    "balanced": {
        "label": "Balanced 1080p",
        "generation_dimensions": {
            "16:9": (960, 544),
            "9:16": (544, 960),
            "1:1": (704, 704),
        },
        "steps": 20,
        "sampler": "res_multistep",
    },
    "quality": {
        "label": "Maximum H3 detail",
        "generation_dimensions": {
            "16:9": (1344, 768),
            "9:16": (768, 1344),
            "1:1": (768, 768),
        },
        "steps": 20,
        "sampler": "res_multistep",
    },
}
LOCAL_OUTPUT_DIMENSIONS = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
}


def _next_asset_version(
    manifest: dict[str, Any],
    *,
    asset_types: set[str],
    shot_number: int | None = None,
    entity: str = "",
) -> int:
    versions = [0]
    for candidate in manifest.get("candidates", []):
        if not isinstance(candidate, dict) or candidate.get("asset_type") not in asset_types:
            continue
        if shot_number is not None and candidate.get("shot_number") != shot_number:
            continue
        if entity and str(candidate.get("entity") or "") != entity:
            continue
        value = candidate.get("version", 1)
        if isinstance(value, int) and not isinstance(value, bool):
            versions.append(value)
    return min(999, max(versions) + 1)


def create_local_production(
    workspace_root: Path,
    *,
    title: str,
    slug: str,
    source_text: str,
    target_seconds: int = 20,
    aspect_ratio: str = "16:9",
    visual_style: str = "cinematic Chinese fantasy realism",
    language: str = "zh-CN",
    rights_basis: str,
    generation_profile: str = "balanced",
    auto_queue_video: bool = True,
    source_images: list[dict[str, Any]] | None = None,
    planner_provider: str = LOCAL_PLAN_PROVIDER,
    book_title: str = "",
    book_author: str = "",
    chapters: str = "",
    production_mode: str = "legacy",
    initial_brief: dict[str, Any] | None = None,
    image_mode: str = "local_flux",
    deflicker: bool = False,
    speech_mode: str = "native",
) -> dict[str, Any]:
    from mythoframe.speech_pipeline import MODES as SPEECH_MODES
    if speech_mode not in SPEECH_MODES:
        raise ValueError("请选择有效的配音方式。")
    if speech_mode != "native":
        from mythoframe.voice_tools import status as voice_status
        if not voice_status(workspace_root)["ready"]:
            raise ValueError("固定声线模型尚未就绪，不会自动下载。")
    if type(deflicker) is not bool:
        raise ValueError("deflicker must be an explicit boolean")
    if deflicker and comfy_profile(workspace_root) not in COMFY_RELAY_PROFILES:
        raise ValueError("本机去闪烁需要已验收的新版引擎。")
    if image_mode not in {"local_flux", "manual_gpt"}:
        raise ValueError("Invalid image mode.")
    if planner_provider not in PLAN_PROVIDERS:
        raise ValueError("Choose Codex or the offline planner.")
    if production_mode not in {"legacy", "storyboards", "automatic", "plan"}:
        raise ValueError("Invalid production mode.")
    title = _text(title, "title", 200)
    source_text = str(source_text or "").strip()
    if len(source_text) > 150_000:
        raise ValueError("source_text cannot exceed 150000 characters.")
    staged_images = _stage_source_images(workspace_root, source_images or [])
    if not source_text and not staged_images:
        raise ValueError("Supply source text, at least one source image, or both.")
    rights_basis = _rights_basis(rights_basis)
    generation_profile = _generation_profile(generation_profile)
    target_seconds = _target_seconds(target_seconds)
    if aspect_ratio not in {"16:9", "9:16", "1:1"}:
        raise ValueError("aspect_ratio must be 16:9, 9:16, or 1:1.")
    visual_style = _text(visual_style, "visual_style", 1000)
    language = _text(language, "language", 40)
    requested_slug = str(slug or "").strip()
    project_slug = (
        slugify(requested_slug)
        if requested_slug
        else f"local-movie-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    )
    path = project_dir(workspace_root, project_slug)
    if path.exists():
        raise FileExistsError(f"Project already exists: {project_slug}")
    try:
        init_project(
            workspace_root,
            ProjectSpec(
                slug=project_slug,
                title=title,
                aspect_ratio=aspect_ratio,
                runtime=f"about {target_seconds} seconds",
                source_type="user_supplied",
            ),
        )
        image_records = []
        for index, staged in enumerate(staged_images, start=1):
            relative = Path("inputs") / "source_material" / f"material-{index:02d}{Path(staged.original_name).suffix.lower()}"
            destination = path / relative
            atomic_write_bytes(destination, staged.path.read_bytes())
            image_records.append(
                {
                    "path": relative.as_posix(),
                    "original_name": staged.original_name,
                    "content_type": staged.content_type,
                    "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
                }
            )
    finally:
        for staged in staged_images:
            staged.path.unlink(missing_ok=True)
    payload = {
        "title": title,
        "source_text": source_text,
        "source_images": image_records,
        "target_seconds": target_seconds,
        "aspect_ratio": aspect_ratio,
        "visual_style": visual_style,
        "language": language,
        "rights_basis": rights_basis,
        "generation_profile": generation_profile,
        "upscale_model": UPSCALE_MODELS["relay_x2"] if comfy_profile(workspace_root) in COMFY_RELAY_PROFILES and generation_profile in {"balanced", "turbo"} and aspect_ratio in {"16:9", "9:16"} else UPSCALE_MODELS["realesrgan_x2"],
        "rights_confirmed_utc": datetime.now(timezone.utc).isoformat(),
        "auto_queue_video": bool(auto_queue_video),
        "studio_version": LOCAL_STUDIO_VERSION,
        "planner_provider": planner_provider,
        "book_title": str(book_title).strip()[:200],
        "book_author": str(book_author).strip()[:200],
        "chapters": str(chapters).strip()[:300],
        "production_mode": production_mode,
        "image_mode": image_mode,
    }
    if deflicker:
        payload["deflicker_strength"] = 0.35
    if speech_mode != "native":
        payload["speech_mode"] = speech_mode
    if planner_provider == "codex_director":
        payload["director_config"] = {"model": CODEX_DIRECTOR_MODEL, "reasoning_effort": CODEX_DIRECTOR_EFFORT}
    model = planning_model(payload)
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    if initial_brief is not None:
        atomic_write_text(path / "episode_brief.json", json.dumps(initial_brief, ensure_ascii=False, indent=2) + "\n")
    with project_lock(path):
        job = JobStore(workspace_root).create_job(
            project_slug=project_slug,
            kind=LOCAL_PLAN_KIND,
            provider=planner_provider,
            input=payload,
            idempotency_key=make_idempotency_key(
                project_slug=project_slug,
                stage="local_plan",
                shot_number=None,
                input_hash=digest,
                provider=planner_provider,
                model=model,
            ),
            requires_approval=False,
            estimated_cost="Codex subscription" if planner_provider == "codex_director" else "0 LOCAL",
            estimated_cost_amount=0.0,
            cost_currency="LOCAL",
            stage="local_plan",
            input_hash=digest,
            model=model,
            settings={
                "provider_id": planner_provider,
                "model": model,
                "reasoning_effort": CODEX_DIRECTOR_EFFORT if planner_provider == "codex_director" else None,
                "mode": "subscription_director_local_media" if planner_provider == "codex_director" else "local",
                "paid": False,
                "studio_version": LOCAL_STUDIO_VERSION,
            },
            max_concurrency=1,
            candidate_limit=1,
        )
        if initial_brief is not None:
            from mythoframe.studio import save_json
            save_json(path / "production" / "run.json", {"job_ids": [job.id], "phase": "directing"})
    return {"project_path": path, "project_slug": project_slug, "job": job}


def run_local_plan(workspace_root: Path, project_path: Path, payload: dict[str, Any], *, cancelled=None) -> dict[str, Any]:
    if payload.get("planner_provider") == BONSAI_PROVIDER:
        from mythoframe.bonsai_director import bonsai_session
        with bonsai_session(workspace_root, project_path / "outputs" / "director" / "bonsai", cancelled) as client:
            return _run_local_plan(workspace_root, project_path, payload, cancelled=cancelled, bonsai_client=client)
    return _run_local_plan(workspace_root, project_path, payload, cancelled=cancelled)


def _run_local_plan(workspace_root: Path, project_path: Path, payload: dict[str, Any], *, cancelled=None, bonsai_client=None) -> dict[str, Any]:
    codex = payload.get("planner_provider") == "codex_director"
    if not codex and bonsai_client is None:
        require_ollama_model(workspace_root)
    target_seconds = _target_seconds(payload.get("target_seconds"))
    shot_count = max(2, min(18, math.ceil(target_seconds / 5)))
    schema = _plan_schema(shot_count)
    source = str(payload.get("source_text") or "").strip()
    if len(source) > 150_000:
        raise ValueError("source_text cannot exceed 150000 characters.")
    if not source and not payload.get("source_images"):
        raise ValueError("Local planning requires source text or source images.")
    prompt = _planner_prompt(payload, source, shot_count, schema)
    evidence_root = project_path / "outputs" / "director"
    if payload.get("director_attempt"):
        attempt = str(payload["director_attempt"])
        if not re.fullmatch(r"[a-f0-9]{32}", attempt):
            raise ValueError("Invalid director attempt identifier")
        evidence_root /= "attempt-" + attempt
    def propose(text: str, round_number: int, *, response_schema=None, stage="plan") -> dict[str, Any]:
        output_schema = response_schema if response_schema is not None else schema
        if not codex and bonsai_client is None:
            return _ollama_plan(text, output_schema, project_path=project_path, source_images=payload.get("source_images"))
        from mythoframe.codex_director import direct_json
        from mythoframe.director_skills import STORYBOARD_SKILL
        from mythoframe.comfy_h3 import _prepared_frame_source
        images = [_prepared_frame_source(workspace_root, project_path.name, item) for item in payload.get("source_images", [])]
        if bonsai_client is not None:
            return bonsai_client.direct(text, output_schema, images=images,
                evidence=evidence_root / "bonsai" / f"{stage}-{round_number}")
        return direct_json(text, output_schema, images=images, cancelled=cancelled,
                           skill=STORYBOARD_SKILL, model=planning_model(payload),
                           evidence=evidence_root / f"{stage}-{round_number}")

    prompt += (
        "\n\nDIRECTOR'S BRIEF: Adapt only the supplied chapter content. Preserve names, relationships, "
        "motivations and causal events. Never substitute a generic fantasy story for the source. "
        "Write a dramatic playable scene, not four caption summaries. Start with a visible problem or confrontation, "
        "give every spoken line a clear speaker and addressee, show a choice and its consequence, then a sharp payoff "
        "or episode hook. Use medium shots, reaction shots and inserts, modest grounded motion, and a small cast. "
        "Keep scene changes to a minimum. All image/video/camera/audio control prose must be English; "
        "character names, readable script, dialogue and narration may be Chinese. "
        "shots.visual_description is user-facing narrative prose, not a model control prompt: write it in the "
        "same language as story_arc, naming visible actors, actions and outcomes explicitly. "
        "Each shot performs one simple action. "
        "Write positive composition instructions, and describe only the current shot in sound/music fields. "
        "Avoid a scene where the camera has to invent the other side of a complex set. "
        "Do not claim any image, audio or video has already been generated."
        " Reserve narration for essential context or internal information that cannot be shown. "
        "Do not add narration merely to repeat visible actions or recap the final payoff; allow silent reactions and sound-effect beats. "
        "Preserve source meaning and explicitly requested narration."
        " In voice_lines.speaker use only the exact character name or 旁白; put addressee and acting directions in video_prompt/voice_style, not inside the speaker name."
    )
    if payload.get("director_feedback"):
        prompt += "\nPREVIOUS SCRIPT:\n" + str(payload.get("previous_script", "")) + "\nREQUESTED REVISION:\n" + str(payload["director_feedback"])
    plan = propose(prompt, 0)
    repair_count = 0
    while True:
        try:
            normalized = _normalize_plan(plan, payload, shot_count)
            break
        except ValueError as exc:
            if repair_count >= 2:
                raise ValueError(
                    f"Local planner could not reconcile its production plan after {repair_count} repair passes: {exc}"
                ) from exc
            repair_count += 1
            localized = _description_localization_task(plan, payload, str(exc)) if repair_count == 1 else None
            if localized is not None:
                repair_prompt, repair_schema = localized
                repair = propose(repair_prompt, repair_count, response_schema=repair_schema, stage="description-localization")
                plan = _apply_description_localization(plan, repair)
                continue
            repair_prompt = _planner_repair_prompt(
                plan,
                validation_error=str(exc),
                shot_count=shot_count,
            )
            plan = propose(repair_prompt, repair_count)
    if cancelled is not None and cancelled():
        return {"message": "Directing stopped before applying the plan; no generation queued."}
    with project_lock(project_path):
        if cancelled is not None and cancelled():
            return {"message": "Directing cancelled; no changes applied."}
        if payload.get("base_plan_sha256"):
            from mythoframe.studio import plan_digest
            if plan_digest(project_path) != payload["base_plan_sha256"]:
                raise ValueError("The plan changed during directing. The saved proposal was not applied; refresh and retry.")
        _write_plan(project_path, payload, normalized)
    jobs: list[Job] = []
    upscale_jobs: list[Job] = []
    if payload.get("image_mode") == "manual_gpt":
        from mythoframe.manual_images import prepare_manual_images
        if cancelled is not None and cancelled():
            return {"message": "Directing stopped; no image handoff created."}
        packet = prepare_manual_images(workspace_root, project_path.name, from_plan=True)
        return {"message": "剧本已完成。复制网页出图提示词，上传图片后继续本地动画。",
                "manual_image_tasks": packet["total"], "queued_video_jobs": 0}
    if payload.get("production_mode") in {"storyboards", "automatic"}:
        from mythoframe.studio import enqueue_storyboards
        with project_lock(project_path):
            if cancelled is not None and cancelled():
                return {"message": "Directing stopped; no storyboard work queued."}
            preflight = enqueue_storyboards(workspace_root, project_path.name,
                                           automatic=payload.get("production_mode") == "automatic")
        return {"message": "Script and shot plan ready; preparing storyboards.", "storyboard_job_id": preflight.id,
                "queued_video_jobs": 0, "planning_provider": payload.get("planner_provider", LOCAL_PLAN_PROVIDER)}
    if payload.get("auto_queue_video") is True:
        jobs = enqueue_local_h3_shot_bundles(workspace_root, project_path.name)
        upscale_jobs = enqueue_local_h3_upscales(workspace_root, project_path.name, jobs)
        preview_job = enqueue_local_preview(
            workspace_root,
            project_path.name,
            jobs,
            delivery_jobs=upscale_jobs,
        )
    else:
        preview_job = None
    return {
        "message": (
            "Local production plan completed without a repair pass."
            if repair_count == 0
            else f"Local production plan completed after {repair_count} bounded repair pass"
                 f"{'es' if repair_count != 1 else ''}; review the canonical plan before generation."
        ),
        "planning_model": planning_model(payload),
        "planning_reasoning_effort": CODEX_DIRECTOR_EFFORT if codex else None,
        "planner_repair_count": repair_count,
        "shot_count": shot_count,
        "queued_video_jobs": [job.id for job in jobs],
        "queued_upscale_jobs": [job.id for job in upscale_jobs],
        "queued_preview_job": preview_job.id if preview_job else "",
        "character_count": len(normalized["characters"]),
        "deliverables": [
            "source_brief.md",
            "adaptation.md",
            "script.md",
            "characters.json",
            "worlds.json",
            "continuity_plan.json",
            "shot_table.csv",
            "image_prompts.csv",
            "video_prompts.csv",
            "voice_lines.csv",
            "sound_plan.csv",
        ],
    }


def enqueue_local_preview(
    workspace_root: Path,
    slug: str,
    media_jobs: list[Job],
    *,
    delivery_jobs: list[Job] | None = None,
) -> Job:
    source_job_ids = [job.id for job in media_jobs]
    delivery_job_ids = [job.id for job in (delivery_jobs or media_jobs)]
    dependency_ids = list(dict.fromkeys([*source_job_ids, *delivery_job_ids]))
    if not source_job_ids:
        raise ValueError("An automatic preview requires at least one local H3 media job.")
    studio_version = LOCAL_STUDIO_VERSION if delivery_jobs else 1
    preview_model = (
        "ffmpeg-h3-upscaled-preview-v2"
        if studio_version >= 2 and bool(delivery_jobs)
        else "ffmpeg-h3-native-audio-preview-v1"
    )
    payload = {
        "media_job_ids": dependency_ids,
        "source_job_ids": source_job_ids,
        "delivery_job_ids": delivery_job_ids,
        "depends_on_job_ids": dependency_ids,
        "selection_policy": "single_generated_take_auto_selected_for_unreviewed_preview",
        "human_release_review_required": True,
        "studio_version": studio_version,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return JobStore(workspace_root).create_job(
        project_slug=slug,
        kind=LOCAL_PREVIEW_KIND,
        provider=LOCAL_H3_PROVIDER,
        input=payload,
        idempotency_key=make_idempotency_key(
            project_slug=slug,
            stage="automatic_preview",
            shot_number=None,
            input_hash=digest,
            provider=LOCAL_H3_PROVIDER,
            model=preview_model,
        ),
        requires_approval=False,
        estimated_cost="0 LOCAL",
        estimated_cost_amount=0.0,
        cost_currency="LOCAL",
        stage="automatic_preview",
        input_hash=digest,
        model=preview_model,
        settings={
            "network": False,
            "paid": False,
            "release_grade": False,
            "studio_version": studio_version,
            "source_job_ids": source_job_ids,
            "delivery_job_ids": delivery_job_ids,
        },
        max_concurrency=1,
        candidate_limit=1,
    )


def run_local_preview(
    workspace_root: Path,
    project_path: Path,
    payload: dict[str, Any],
    *,
    job_id: str,
) -> dict[str, Any]:
    from mythoframe.renderer import render_rough_cut
    from mythoframe.storage import atomic_copy_file
    from mythoframe.timeline import write_draft_edit_plan

    finishing = _automatic_finishing_settings(project_path)
    raw_ids = payload.get("media_job_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("Automatic preview has no frozen media job list.")
    job_ids = [str(value) for value in raw_ids]
    studio_version = int(payload.get("studio_version") or 1)
    source_ids = {
        str(value)
        for value in (
            payload.get("source_job_ids")
            if isinstance(payload.get("source_job_ids"), list)
            else raw_ids
        )
    }
    delivery_ids = {
        str(value)
        for value in (
            payload.get("delivery_job_ids")
            if isinstance(payload.get("delivery_job_ids"), list)
            else raw_ids
        )
    }
    store = JobStore(workspace_root)
    media_jobs = [store.get_job(value) for value in job_ids]
    incomplete = [job.id for job in media_jobs if job.state != "succeeded"]
    if incomplete:
        raise RuntimeError(
            "Automatic preview cannot run until every frozen H3 job succeeds: "
            + ", ".join(incomplete)
        )

    manifest = load_asset_manifest(project_path)
    candidates = [
        item for item in manifest.get("candidates", [])
        if isinstance(item, dict)
        and isinstance(item.get("provenance"), dict)
        and str(item["provenance"].get("job_id") or "") in job_ids
    ]
    source_jobs = [job for job in media_jobs if job.id in source_ids]
    expected_shots = sorted(int(job.shot_number or 0) for job in source_jobs)
    if studio_version >= 3:
        _validate_shared_cut_boundaries(project_path, candidates, expected_shots)
    selected: list[str] = []
    for shot_number in expected_shots:
        for asset_type in ("storyboard", "video_clip"):
            eligible_job_ids = source_ids if asset_type == "storyboard" else delivery_ids
            matches = [
                item for item in candidates
                if item.get("asset_type") == asset_type
                and int(item.get("shot_number") or 0) == shot_number
                and str(item.get("provenance", {}).get("job_id") or "") in eligible_job_ids
                and (asset_type != "storyboard" or item.get("label") != "exit_keyframe")
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"Automatic preview expected exactly one {asset_type} for shot {shot_number}; found {len(matches)}."
                )
            candidate_id = str(matches[0]["candidate_id"])
            set_asset_status(
                project_path,
                candidate_id,
                status="selected",
                notes=(
                    "Automatically selected because this local job produced one take. "
                    "This is preview selection only; continuity, motion, and audio remain unreviewed."
                ),
            )
            selected.append(candidate_id)
    references = [
        item for item in candidates
        if item.get("asset_type") == "reference"
        and str(item.get("provenance", {}).get("job_id") or "") in source_ids
    ]
    if len(references) == 1:
        reference_id = str(references[0]["candidate_id"])
        set_asset_status(
            project_path,
            reference_id,
            status="selected",
            notes="Automatically selected as the deterministic local cast lock; human continuity review remains required.",
        )
        selected.append(reference_id)

    write_draft_edit_plan(project_path)
    if finishing["preserve_anchored_frames"]:
        from mythoframe.anchor_finishing import preserve_anchor_endpoints
        preserve_anchor_endpoints(project_path)
    from mythoframe.reviewed_cuts import apply_reviewed_cuts
    apply_reviewed_cuts(project_path)
    from mythoframe.reviewed_speech import apply_reviewed_speech
    guided_raw = [c for c in candidates if c.get("asset_type") == "video_clip" and c.get("label") == "raw_h3_master"
                  and c.get("provenance", {}).get("job_id") in source_ids]
    guided_shots = {int(c["shot_number"]) for c in guided_raw if c.get("provenance", {}).get("settings", {}).get("fixed_voice_guides")}
    apply_reviewed_speech(project_path, exclude_shots=guided_shots)
    from mythoframe.speech_pipeline import apply_caption_anchors
    apply_caption_anchors(project_path, guided_raw)
    aspect = _aspect_ratio(project_path)
    generation = _project_generation_settings(project_path)
    width, height = generation["output_dimensions"]
    cache = workspace_root / ".mythoframe" / "local-preview" / job_id
    temporary = cache / "automatic-preview.mp4"
    rendered = render_rough_cut(
        project_path,
        temporary,
        width=width,
        height=height,
        frame_rate=24,
        subtitle_mode=finishing["subtitle_mode"],
        normalize_audio=True,
        native_audio_boundary_fade_seconds=0.05,
        native_audio_tail_crossfade_seconds=finishing["native_audio_tail_crossfade_seconds"],
    )
    imported = import_asset(
        project_path,
        rendered,
        "export",
        candidate_id=f"local-auto-preview-{job_id}",
        provider="local_minimax_h3",
        model=(
            f"MiniMax-H3-Base-FL2VA-INT8 + {generation['upscale_model']} + deterministic FFmpeg"
            if studio_version >= 2
            else "MiniMax-H3-Base-FL2VA-INT8 + deterministic FFmpeg"
        ),
        settings={
            "release_grade": False,
            "human_review_required": True,
            "generation_profile": generation["profile"],
            "generation_dimensions": list(generation["generation_dimensions"]),
            "output_dimensions": list(generation["output_dimensions"]),
            "upscale_model": generation["upscale_model"],
            "automatic_finishing": finishing,
        },
        job_id=job_id,
        input_hash=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        import_method="local_automatic_preview",
        notes=(
            "Automatic unreviewed preview. Do not treat as release accepted until continuity, "
            "motion, the normalized H3-derived audio mix, subtitles, and the exact export "
            "pass human review."
        ),
        label="automatic_preview",
        version=None,
        original_filename=rendered.name,
        mime_type="video/mp4",
    )
    sidecars: dict[str, str] = {}
    for suffix, key in ((".render.json", "render_report"), (".srt", "subtitles")):
        source = rendered.with_suffix(suffix)
        if source.is_file():
            destination = imported.destination.with_suffix(suffix)
            if suffix == ".render.json":
                _rebind_automatic_preview_report(
                    source,
                    destination,
                    imported.destination,
                    project_path,
                    job_id,
                )
            else:
                atomic_copy_file(source, destination)
                _rebind_automatic_preview_subtitle_manifest(project_path, destination)
            sidecars[key] = destination.relative_to(project_path).as_posix()
    return {
        "preview_path": imported.destination.relative_to(project_path).as_posix(),
        "preview_candidate_id": imported.candidate_id,
        "selected_candidate_ids": selected,
        **sidecars,
        "release_grade": False,
        "human_review_required": True,
        "message": (
            "Automatic H3-derived normalized-audio preview rendered; human review gates "
            "remain open."
        ),
    }


def _automatic_finishing_settings(project: Path) -> dict[str, Any]:
    """Opt-in episode finishing, validated before automatic selection mutates.

    Tail bridges use real spare audio only (renderer-enforced), never picture
    dissolves or shifted dialogue. Legacy projects keep sidecar-only behavior.
    """
    bible = _read_json(project / "project_bible.json")
    value = bible.get("generation_policy", {}).get("automatic_finishing", {})
    if not isinstance(value, dict):
        raise ValueError("automatic_finishing must be an object.")
    mode = value.get("subtitle_mode", "sidecar")
    if mode not in {"sidecar", "burn_in", "none"}:
        raise ValueError("automatic_finishing subtitle_mode must be sidecar, burn_in or none.")
    tail = value.get("native_audio_tail_crossfade_seconds", 0.0)
    if isinstance(tail, bool) or not isinstance(tail, (int, float)) or not math.isfinite(tail) or not 0 <= tail <= 0.5:
        raise ValueError("automatic_finishing audio tail must be finite and between 0 and 0.5 seconds.")
    preserve = value.get("preserve_anchored_frames", False)
    if type(preserve) is not bool:
        raise ValueError("preserve_anchored_frames must be a boolean.")
    return {"subtitle_mode": mode, "native_audio_tail_crossfade_seconds": float(tail), "preserve_anchored_frames": preserve}


def _validate_shared_cut_boundaries(
    project_path: Path,
    candidates: list[dict[str, Any]],
    expected_shots: list[int],
) -> None:
    """Prove every planned hard cut reuses one exact frozen boundary image."""

    by_slot = {
        (int(item.get("shot_number") or 0), str(item.get("label") or "")): item
        for item in candidates
        if item.get("asset_type") == "storyboard"
    }
    for left_number, right_number in zip(expected_shots, expected_shots[1:]):
        left = by_slot.get((left_number, "exit_keyframe"))
        right = by_slot.get((right_number, "entry_keyframe"))
        if left is None:
            # A fade boundary intentionally has no shared exit keyframe.
            continue
        if left.get("provenance", {}).get("settings", {}).get("continuity_mode") == "scene_change":
            # This terminal frame belongs to the outgoing scene, not the next
            # scene's entry composition. The edit performs the location jump.
            continue
        if right is None:
            raise RuntimeError(
                f"Cut boundary after shot {left_number} has no next-shot entry keyframe."
            )
        left_settings = left.get("provenance", {}).get("settings", {})
        right_settings = right.get("provenance", {}).get("settings", {})
        boundary_id = str(left_settings.get("exit_boundary_id") or "")
        if not boundary_id or boundary_id != str(right_settings.get("entry_boundary_id") or ""):
            raise RuntimeError(
                f"Cut boundary after shot {left_number} does not share one frozen boundary ID."
            )
        contracts = (
            (
                "prompt",
                left_settings.get("last_frame_prompt_sha256"),
                right_settings.get("storyboard_prompt_sha256"),
            ),
            ("seed", left_settings.get("last_frame_seed"), right_settings.get("storyboard_seed")),
            ("world lock", left_settings.get("world_prompt_sha256"), right_settings.get("world_prompt_sha256")),
            ("world seed", left_settings.get("world_seed"), right_settings.get("world_seed")),
        )
        for label, left_value, right_value in contracts:
            if left_settings.get("continuity_mode") == "environment_reveal" and label in {"world lock", "world seed"}:
                # Its subject/camera bridge deliberately changes the world;
                # the boundary ID, prompt, seed and exact PNG must still match.
                continue
            if left_value in (None, "") or left_value != right_value:
                raise RuntimeError(
                    f"Cut boundary {boundary_id} has mismatched {label} provenance."
                )
        paths: list[Path] = []
        for item in (left, right):
            relative = Path(str(item.get("path") or ""))
            resolved = (project_path / relative).resolve()
            if not relative.as_posix() or not resolved.is_relative_to(project_path.resolve()) or not resolved.is_file():
                raise RuntimeError(f"Cut boundary {boundary_id} is missing a confined keyframe file.")
            paths.append(resolved)
        digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
        if digests[0] != digests[1]:
            raise RuntimeError(
                f"Cut boundary {boundary_id} regenerated different pixels; automatic assembly stopped for review."
            )


def _rebind_automatic_preview_report(
    source_report: Path,
    destination_report: Path,
    imported_video: Path,
    project_path: Path,
    job_id: str,
) -> None:
    report = _read_json(source_report)
    report["output"] = imported_video.relative_to(project_path).as_posix()
    report["output_sha256"] = hashlib.sha256(imported_video.read_bytes()).hexdigest()
    report["automatic_preview"] = {
        "release_grade": False,
        "human_review_required": True,
        "source_job_id": job_id,
    }
    subtitles = report.get("subtitles")
    if isinstance(subtitles, dict):
        subtitles["sidecar"] = (
            imported_video.with_suffix(".srt").relative_to(project_path).as_posix()
        )
    atomic_write_text(
        destination_report,
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
    )


def _rebind_automatic_preview_subtitle_manifest(
    project_path: Path,
    exported_srt: Path,
) -> None:
    """Bind the canonical subtitle manifest to the portable exported sidecar."""

    manifest_path = project_path / "assets" / "exports" / "subtitles.manifest.json"
    if not manifest_path.is_file():
        return
    manifest = _read_json(manifest_path)
    outputs = manifest.get("outputs")
    srt = outputs.get("srt") if isinstance(outputs, dict) else None
    if not isinstance(srt, dict):
        raise RuntimeError("The generated subtitle manifest has no SRT output record.")
    srt["path"] = exported_srt.relative_to(project_path).as_posix()
    srt["sha256"] = hashlib.sha256(exported_srt.read_bytes()).hexdigest()
    atomic_write_text(
        manifest_path,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )


def enqueue_local_h3_shot_bundles(
    workspace_root: Path,
    slug: str,
    *,
    prepared_frames_by_shot: dict[int, dict[str, Any]] | None = None,
    shot_numbers: list[int] | None = None,
    allow_partial_prepared_frames: bool = False,
) -> list[Job]:
    """Validate the whole production, then queue only the requested shots.

    A proof-shot selection does not weaken canonical validation or change the
    canonical first shot's ownership of the shared cast reference. Explicit
    partial preparation permits unrelated missing art, never missing proof
    inputs or adjacent exact-boundary evidence. Full episode remains strict.
    """
    from mythoframe.application import enqueue_external_batch

    project = project_dir(workspace_root, slug)
    if not source_rights_cleared(project):
        raise PermissionError(
            "Local generation is blocked until project_bible.json records a cleared "
            "source-rights status and evidence."
        )
    shots = _read_csv(project / "shot_table.csv")
    voice_lines = _read_csv(project / "voice_lines.csv")
    characters = _read_json(project / "characters.json").get("characters", [])
    bible = _read_json(project / "project_bible.json")
    project_metadata = bible.get("project", {}) if isinstance(bible, dict) else {}
    creative_direction = bible.get("creative_direction", {}) if isinstance(bible, dict) else {}
    generation_policy = bible.get("generation_policy", {}) if isinstance(bible, dict) else {}
    continuity_path = project / "continuity_plan.json"
    continuity_plan = _read_json(continuity_path) if continuity_path.is_file() else {}
    continuity_rows = {
        int(item.get("shot_number") or 0): item
        for item in continuity_plan.get("shots", [])
        if isinstance(item, dict)
    }
    boundary_rows = {
        str(item.get("boundary_id") or ""): item
        for item in continuity_plan.get("boundaries", [])
        if isinstance(item, dict) and str(item.get("boundary_id") or "")
    }
    global_audio = (
        continuity_plan.get("global_audio", {})
        if isinstance(continuity_plan.get("global_audio"), dict)
        else {}
    )
    worlds_path = project / "worlds.json"
    worlds = _read_json(worlds_path) if worlds_path.is_file() else {}
    language = (
        str(
            (creative_direction.get("language") if isinstance(creative_direction, dict) else "")
            or (project_metadata.get("language") if isinstance(project_metadata, dict) else "")
            or "zh-CN"
        )
    )
    if not shots:
        raise ValueError("Local H3 queueing requires canonical shots.")
    selected_numbers: set[int] | None = None
    if shot_numbers is not None:
        if not isinstance(shot_numbers, list) or not shot_numbers or any(
            type(number) is not int for number in shot_numbers
        ):
            raise ValueError("shot_numbers must be a nonempty list of integer canonical shot numbers.")
        selected_numbers = set(shot_numbers)
        if len(selected_numbers) != len(shot_numbers):
            raise ValueError("shot_numbers must not contain duplicates.")
        canonical_numbers = {int(shot["shot_number"]) for shot in shots}
        if not selected_numbers.issubset(canonical_numbers):
            raise ValueError("shot_numbers must contain only canonical shot numbers.")
    if allow_partial_prepared_frames and (selected_numbers is None or prepared_frames_by_shot is None):
        raise ValueError("Partial preparation is only supported for an explicit proof-shot selection with frozen frames.")
    if prepared_frames_by_shot is not None:
        from mythoframe.comfy_h3 import _prepared_frame_source

        canonical_numbers = {int(shot["shot_number"]) for shot in shots}
        supplied_numbers = set(prepared_frames_by_shot)
        if not supplied_numbers.issubset(canonical_numbers):
            raise ValueError("Prepared frames contain non-canonical shots.")
        if allow_partial_prepared_frames:
            required_numbers = set(selected_numbers) | {int(shots[0]["shot_number"])}
            for current, following in zip(shots, shots[1:]):
                left, right = int(current["shot_number"]), int(following["shot_number"])
                if continuity_rows.get(left, {}).get("continuity_mode") in {"match_action", "environment_reveal"} and ({left, right} & selected_numbers):
                    required_numbers.update((left, right))
            if not required_numbers.issubset(supplied_numbers):
                raise ValueError("Partial proof requires its cast, selected shots and adjacent exact-boundary frames.")
        elif supplied_numbers != canonical_numbers:
            raise ValueError("Prepared frame preflight must cover every canonical shot.")
        for shot in shots:
            number = int(shot["shot_number"])
            if number not in supplied_numbers:
                continue
            expected = {"entry"}
            if continuity_rows.get(number, {}).get("use_exit_keyframe") is True:
                expected.add("exit")
            if shot is shots[0]:
                expected.add("cast")
            frame_set = prepared_frames_by_shot[number]
            if set(frame_set) != expected:
                raise ValueError(f"Shot {number} prepared frame roles do not match its canonical plan.")
            for frame in frame_set.values():
                _prepared_frame_source(workspace_root, slug, frame)
        for current, following in zip(shots, shots[1:]):
            number = int(current["shot_number"])
            if number not in supplied_numbers or int(following["shot_number"]) not in supplied_numbers:
                continue
            if continuity_rows.get(number, {}).get("continuity_mode") in {"match_action", "environment_reveal"}:
                exit_frame = prepared_frames_by_shot[number].get("exit", {})
                entry_frame = prepared_frames_by_shot[int(following["shot_number"])]["entry"]
                if not exit_frame.get("sha256") or exit_frame["sha256"] != entry_frame["sha256"]:
                    raise ValueError(f"Shot {number} match-action cut must reuse its exact exit file as the next entry before H3 generation.")
    if int(generation_policy.get("studio_version") or 1) >= 3:
        reviewed_shots = [
            {**shot, **continuity_rows.get(int(shot["shot_number"]), {})}
            for shot in shots
        ]
        ordered_boundaries = sorted(
            boundary_rows.values(),
            key=lambda item: int(item.get("boundary_number") or 0),
        )
        if len(ordered_boundaries) != len(reviewed_shots) + 1:
            raise ValueError("Local H3 queueing requires the complete ordered continuity boundary plan.")
        _validate_causal_action_contracts(reviewed_shots)
        _validate_boundary_motion_contracts(reviewed_shots, ordered_boundaries)
    # The CSV is an operator-facing deliverable as well as a planning record.
    # Rebind it from the exact canonical files immediately before freezing job
    # inputs, so an approved manual repair cannot leave the UI showing stale
    # prompts that differ from what Comfy receives.
    prompt_path = project / "video_prompts.csv"
    previous_prompt_rows = {
        int(row.get("shot_number") or 0): row
        for row in (_read_csv(prompt_path) if prompt_path.is_file() else [])
    }
    prompt_rows: list[dict[str, Any]] = []
    for shot in shots:
        shot_number = int(shot["shot_number"])
        continuity = continuity_rows.get(shot_number, {})
        entry_boundary = boundary_rows.get(str(continuity.get("entry_boundary_id") or ""), {})
        exit_boundary = boundary_rows.get(str(continuity.get("exit_boundary_id") or ""), {})
        prompt_rows.append(
            {
                **previous_prompt_rows.get(shot_number, {}),
                "shot_number": shot_number,
                "source_image": previous_prompt_rows.get(shot_number, {}).get("source_image")
                or f"assets/storyboards/shot_{shot_number:03d}_img_v001.png",
                "prompt": _h3_prompt(
                    {**shot, **continuity},
                    voice_lines,
                    language=language,
                    entry_boundary=entry_boundary,
                    exit_boundary=exit_boundary,
                    global_audio=global_audio,
                ),
                "duration": shot.get("duration") or "5s",
                "status": previous_prompt_rows.get(shot_number, {}).get("status") or "draft",
                "selected_clip": previous_prompt_rows.get(shot_number, {}).get("selected_clip") or "",
            }
        )
    with project_lock(project):
        atomic_write_text(
            project / "video_prompts.csv",
            _csv_text("video_prompts.csv", prompt_rows),
            newline="",
        )
    identity_prompt = _identity_prompt(characters)
    identity_hash = hashlib.sha256(identity_prompt.encode("utf-8")).digest()
    identity_seed = int.from_bytes(identity_hash[:8], "big")
    # One deterministic lineup is the shared identity anchor for the complete cast.
    # The reference importer treats this reserved entity as applying to every
    # character instead of incorrectly attaching a group sheet to character one.
    character_id = "shared-cast-lock"
    manifest = load_asset_manifest(project)
    source_material = sorted(
        path for path in (project / "inputs" / "source_material").glob("*")
        if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    )
    identity_source_image = (
        source_material[0].relative_to(project).as_posix() if source_material else ""
    )
    if prepared_frames_by_shot is not None:
        declared_images = bible.get("source", {}).get("source_images", [])
        identity_source_image = declared_images[0]["path"] if declared_images else ""
    aspect = _aspect_ratio(project)
    generation = _project_generation_settings(project)
    if generation["turbo_lora"]:
        require_h3_turbo_models(workspace_root)
    from mythoframe.speech_pipeline import enqueue_speech, policy_digest
    fixed_voice_job_id, speech_policy = enqueue_speech(workspace_root, project)
    shot_cast_rows = generation_policy.get("shot_cast", []) if isinstance(generation_policy, dict) else []
    shot_cast = {
        int(item.get("shot_number") or 0): [str(value) for value in item.get("character_ids", [])]
        for item in shot_cast_rows
        if isinstance(item, dict) and isinstance(item.get("character_ids"), list)
    }
    characters_by_id = {
        str(item.get("id") or ""): item for item in characters if isinstance(item, dict)
    }
    jobs: list[Job] = []
    for index, shot in enumerate(shots):
        shot_number = int(shot["shot_number"])
        if selected_numbers is not None and shot_number not in selected_numbers:
            continue
        continuity = continuity_rows.get(shot_number, {})
        planned_shot = {**shot, **continuity}
        entry_boundary = boundary_rows.get(str(continuity.get("entry_boundary_id") or ""), {})
        exit_boundary = boundary_rows.get(str(continuity.get("exit_boundary_id") or ""), {})
        if int(generation["studio_version"]) >= 3 and (not entry_boundary or not exit_boundary):
            raise ValueError(f"Shot {shot_number} is missing its frozen continuity boundary contract.")
        duration = float(str(shot.get("duration") or "5").strip().lower().removesuffix("s"))
        prompt = _h3_prompt(
            planned_shot,
            voice_lines,
            language=language,
            entry_boundary=entry_boundary,
            exit_boundary=exit_boundary,
            global_audio=global_audio,
        )
        character_ids = shot_cast.get(
            shot_number,
            _infer_shot_character_ids(shot, characters),
        )
        entry_cast = list(entry_boundary.get("character_ids") or character_ids)
        storyboard_prompt = _storyboard_prompt(
            {**planned_shot, "image_prompt": entry_boundary.get("frame_prompt") or shot.get("image_prompt")},
            entry_cast,
            characters_by_id,
        )
        use_exit_keyframe = continuity.get("use_exit_keyframe") is True
        last_frame_prompt = ""
        if use_exit_keyframe:
            exit_frame_description = (
                str(continuity.get("terminal_frame_prompt") or "").strip()
                if str(continuity.get("continuity_mode") or "") == "scene_change"
                else str(exit_boundary.get("frame_prompt") or "").strip()
            )
            if not exit_frame_description:
                raise ValueError(
                    f"Shot {shot_number} requires a terminal keyframe description."
                )
            last_frame_prompt = _storyboard_prompt(
                {**planned_shot, "image_prompt": exit_frame_description},
                (
                    character_ids
                    if str(continuity.get("continuity_mode") or "") == "scene_change"
                    else list(exit_boundary.get("character_ids") or character_ids)
                ),
                characters_by_id,
            )
        world_prompt = (
            _world_reference_prompt(
                worlds,
                str(continuity.get("scene_id") or ""),
                list(continuity.get("prop_ids") or []),
            )
            if int(generation["studio_version"]) >= 3 else ""
        )
        entry_seed = _stable_plan_seed(project.name, entry_boundary or {"shot": shot_number, "side": "entry"})
        exit_seed = _stable_plan_seed(
            project.name,
            (
                {
                    "shot": shot_number,
                    "side": "scene-terminal",
                    "frame_prompt": str(continuity.get("terminal_frame_prompt") or ""),
                }
                if str(continuity.get("continuity_mode") or "") == "scene_change"
                else exit_boundary or {"shot": shot_number, "side": "exit"}
            ),
        )
        world_seed = _stable_plan_seed(
            project.name,
            {"world_prompt": world_prompt},
        )
        result = enqueue_external_batch(
            workspace_root,
            project.name,
            provider_id="local_minimax_h3",
            stage="shot_bundle",
            shot_numbers=[shot_number],
            candidate_count=2 + int(index == 0) + int(use_exit_keyframe),
            provider_input={
                "project_slug": project.name,
                "prompt": prompt,
                "storyboard_prompt": storyboard_prompt,
                "last_frame_prompt": last_frame_prompt,
                "world_prompt": world_prompt,
                "storyboard_seed": entry_seed,
                "last_frame_seed": exit_seed,
                "world_seed": world_seed,
                "entry_boundary_id": str(entry_boundary.get("boundary_id") or ""),
                "exit_boundary_id": str(exit_boundary.get("boundary_id") or ""),
                "continuity_mode": str(continuity.get("continuity_mode") or "legacy_independent"),
                "transition_out": str(continuity.get("transition_out") or "cut"),
                "identity_prompt": identity_prompt,
                "character_ids": character_ids,
                "use_identity_reference": bool(character_ids),
                "identity_source_image": identity_source_image,
                "identity_seed": identity_seed,
                "character_id": character_id,
                "save_character_reference": index == 0,
                "asset_version": _next_asset_version(
                    manifest,
                    asset_types={"storyboard", "video_clip"},
                    shot_number=shot_number,
                ),
                "reference_version": _next_asset_version(
                    manifest,
                    asset_types={"reference"},
                    entity=character_id,
                ),
                "duration": max(4.0, min(15.0, duration)),
                "generation_profile": generation["profile"],
                "width": generation["generation_dimensions"][0],
                "height": generation["generation_dimensions"][1],
                "steps": generation["steps"],
                "sampler": generation["sampler"],
                "sigma_shift_video": generation["sigma_shift_video"],
                "sigma_shift_audio": generation["sigma_shift_audio"],
                "turbo_lora": generation["turbo_lora"],
                "studio_version": generation["studio_version"],
                **({"fixed_voice_job_id": fixed_voice_job_id, "speech_mode": speech_policy["mode"],
                    "audio_policy_sha256": policy_digest(speech_policy), "depends_on_job_ids": [fixed_voice_job_id]}
                   if fixed_voice_job_id else {}),
                **({"prepared_frames": prepared_frames_by_shot[shot_number]} if prepared_frames_by_shot is not None else {}),
            },
        )
        jobs.extend(result["jobs"])
    return jobs


def enqueue_local_h3_upscales(
    workspace_root: Path,
    slug: str,
    source_jobs: list[Job],
) -> list[Job]:
    """Queue recoverable visual enhancement after each raw H3 clip is durable."""

    project = project_dir(workspace_root, slug)
    if not source_rights_cleared(project):
        raise PermissionError("Local enhancement requires current source-rights clearance.")
    if not source_jobs:
        raise ValueError("Local enhancement requires at least one frozen H3 source job.")
    generation = _project_generation_settings(project)
    if int(generation.get("studio_version") or 1) < 2:
        return []
    store = JobStore(workspace_root)
    jobs: list[Job] = []
    for source_job in source_jobs:
        if source_job.project_slug != project.name or source_job.provider != LOCAL_H3_PROVIDER:
            raise ValueError("Local enhancement source jobs must belong to this H3 project.")
        shot_number = int(source_job.shot_number or 0)
        if shot_number < 1:
            raise ValueError("Local enhancement source jobs require a shot number.")
        raw_version = int(source_job.input.get("asset_version") or 1)
        payload = {
            "stage": "video",
            "operation": "upscale",
            "project_slug": project.name,
            "shot_number": shot_number,
            "candidate_count": 1,
            "source_job_id": source_job.id,
            "depends_on_job_ids": [source_job.id],
            "generation_profile": generation["profile"],
            "source_width": generation["generation_dimensions"][0],
            "source_height": generation["generation_dimensions"][1],
            "output_width": generation["output_dimensions"][0],
            "output_height": generation["output_dimensions"][1],
            "upscale_model": generation["upscale_model"],
            "asset_version": min(999, raw_version + 1),
            "studio_version": LOCAL_STUDIO_VERSION,
            "native_audio_passthrough": True,
            "character_ids": list(source_job.input.get("character_ids") or []),
            "use_identity_reference": source_job.input.get("use_identity_reference") is True,
        }
        if generation.get("deflicker_strength", 0):
            payload["deflicker_strength"] = generation["deflicker_strength"]
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        jobs.append(
            store.create_job(
                project_slug=project.name,
                kind="external:video",
                provider=LOCAL_H3_PROVIDER,
                input=payload,
                idempotency_key=make_idempotency_key(
                    project_slug=project.name,
                    stage="upscale",
                    shot_number=shot_number,
                    input_hash=digest,
                    provider=LOCAL_H3_PROVIDER,
                    model=generation["upscale_model"],
                ),
                requires_approval=False,
                estimated_cost="0 LOCAL",
                estimated_cost_amount=0.0,
                cost_currency="LOCAL",
                stage="video",
                shot_number=shot_number,
                input_hash=digest,
                model=generation["upscale_model"],
                settings={
                    "provider_id": LOCAL_H3_PROVIDER,
                    "model": generation["upscale_model"],
                    "mode": "local",
                    "paid": False,
                    "operation": "upscale",
                    "generation_profile": generation["profile"],
                    "source_dimensions": list(generation["generation_dimensions"]),
                    "output_dimensions": list(generation["output_dimensions"]),
                    "native_audio_passthrough": True,
                    "studio_version": LOCAL_STUDIO_VERSION,
                },
                max_concurrency=1,
                candidate_limit=1,
            )
        )
    return jobs


def _ollama_plan(
    prompt: str,
    schema: dict[str, Any],
    *,
    project_path: Path | None = None,
    source_images: Any = None,
) -> dict[str, Any]:
    user_message: dict[str, Any] = {"role": "user", "content": prompt}
    encoded_images: list[str] = []
    if project_path is not None and isinstance(source_images, list):
        for item in source_images[:4]:
            if not isinstance(item, dict):
                continue
            relative = Path(str(item.get("path") or ""))
            image_path = (project_path / relative).resolve()
            if image_path.is_file() and image_path.is_relative_to(project_path.resolve()):
                encoded_images.append(base64.b64encode(image_path.read_bytes()).decode("ascii"))
    if encoded_images:
        user_message["images"] = encoded_images
    body = {
        "model": OLLAMA_MODEL,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are the planning engine for a Chinese cinematic short-video studio. "
                    "Return only schema-valid JSON. Keep every character visually lockable and every line speakable."
                ),
            },
            user_message,
        ],
        "stream": False,
        "think": False,
        "format": schema,
        "options": {"temperature": 0.25, "num_ctx": 32768},
        "keep_alive": 0,
    }
    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=3600.0) as response:
            raw = response.read(MAX_OLLAMA_RESPONSE_BYTES + 1)
            if len(raw) > MAX_OLLAMA_RESPONSE_BYTES:
                raise RuntimeError("Local Ollama planning response exceeded the 8 MiB safety limit.")
            value = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2001).decode("utf-8", errors="replace")[:2000]
        raise RuntimeError(f"Local Ollama planning failed with HTTP {exc.code}: {detail}") from exc
    message = value.get("message", {}) if isinstance(value, dict) else {}
    content = message.get("content") if isinstance(message, dict) else None
    # Ollama 0.32.9's qwen3-vl renderer currently places schema-constrained
    # output in ``thinking`` even when ``think`` is explicitly false. Accept
    # that local field only when normal content is blank; the same strict JSON
    # parse and downstream schema normalization still apply.
    if (not isinstance(content, str) or not content.strip()) and isinstance(message, dict):
        thinking = message.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            content = thinking
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Local Ollama planning returned no JSON content.")
    try:
        plan = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Local Ollama planning returned invalid structured JSON.") from exc
    if not isinstance(plan, dict):
        raise RuntimeError("Local Ollama planning must return one JSON object.")
    return plan


def _description_localization_task(plan, payload, validation_error):
    """Translate mismatched shot prose before spending a full-plan repair.

    Do not relax semantic validation or use cast lists as proof of action.
    The translator sees only existing shot motion and identity names, never
    the declared story arc that the validator will compare it against.
    """
    if not str(payload.get("language", "")).startswith("zh") or "semantic anchors" not in validation_error:
        return None
    arc = plan.get("story_arc", {})
    if not any(re.search(r"[\u3400-\u9fff]", str(value)) for value in arc.values()):
        return None
    selected = [
        {"shot_number": index, "visual_description": str(shot.get("visual_description") or ""),
         "video_prompt": str(shot.get("video_prompt") or "")}
        for index, shot in enumerate(plan.get("shots", []), 1)
        if isinstance(shot, dict) and not re.search(r"[\u3400-\u9fff]", str(shot.get("visual_description") or ""))
    ]
    if not selected:
        return None
    identities = [{"id": item.get("id"), "name": item.get("name")} for item in plan.get("characters", [])]
    prompt = (
        "Translate the existing visible shot descriptions into natural Chinese (zh-CN). "
        "This is translation only. Preserve the exact actors, spatial direction, physical actions, "
        "contact, negation and outcomes already described. Use the character names in the identity map. "
        "Include motion facts from that shot's video_prompt; omit camera jargon if unnecessary. "
        "Do not add any action or outcome, invent narration/dialogue, or change any technical prompts. "
        "Return only the listed shot numbers and their Chinese visual_description, one per shot.\n"
        + json.dumps({"identities": identities, "shots": selected}, ensure_ascii=False)
    )
    schema = {"type": "object", "additionalProperties": False, "required": ["shots"], "properties": {
        "shots": {"type": "array", "minItems": len(selected), "maxItems": len(selected), "items": {
            "type": "object", "additionalProperties": False, "required": ["shot_number", "visual_description"],
            "properties": {"shot_number": {"type": "integer", "enum": [row["shot_number"] for row in selected]},
                           "visual_description": {"type": "string"}}}}
    }}
    return prompt, schema


def _apply_description_localization(plan, repair):
    shots = plan.get("shots", [])
    expected = {index for index, shot in enumerate(shots, 1)
                if not re.search(r"[\u3400-\u9fff]", str(shot.get("visual_description") or ""))}
    rows = repair.get("shots")
    if not isinstance(rows, list):
        raise ValueError("Shot description translation must return an array.")
    changes = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"shot_number", "visual_description"}:
            raise ValueError("Shot description translation may only change visual_description.")
        number = row["shot_number"]
        text = row["visual_description"]
        if type(number) is not int or number not in expected or number in changes:
            raise ValueError("Shot description translation has duplicate or unknown shot numbers.")
        if not isinstance(text, str) or not text.strip() or len(text) > 10_000 or not re.search(r"[\u3400-\u9fff]", text):
            raise ValueError("Shot description translation must provide Chinese visible-action prose.")
        changes[number] = text.strip()
    if set(changes) != expected:
        raise ValueError("Shot description translation omitted shots.")
    return {**plan, "shots": [{**shot, "visual_description": changes.get(index, shot.get("visual_description"))}
                             for index, shot in enumerate(shots, 1)]}


def _planner_prompt(payload: dict[str, Any], source: str, shot_count: int, schema: dict[str, Any]) -> str:
    return f"""Create a complete production plan for a {payload['target_seconds']}-second short with exactly {shot_count} shots.
Language: {payload['language']}
Aspect ratio: {payload['aspect_ratio']}
Visual style: {payload['visual_style']}

Requirements:
- Adapt only the supplied material; do not invent a different premise.
- Write one plain-language logline and a four-part story_arc (setup, obstacle, action, payoff). Each part must name the visible cause/effect that its shots communicate; do not rely on lore the viewer was never shown.
- Write story_arc and shots.visual_description in the requested user language. Keep image_prompt/video_prompt in English. visual_description must name the actual visible action and result in that shot, not just its cast or a copy of the story arc.
- Make the premise legible without prior context: establish the protagonist and goal, reveal one obstacle, show a causal action, and end with a visible payoff. Set every shot.story_beat to exactly one of `setup`, `obstacle`, `action`, or `payoff`; include all four in that order and make the final shot the visible payoff.
- In the setup, explicitly say or show what the protagonist must do and why now; waiting or posing is not a goal. In multi-character narration, repeat explicit character and object names, not he/she/it/they or 他/她/它; the validator cannot resolve antecedents.
- Give every recurring character immutable face geometry, hair, body, costume, palette, and accessories.
- Put every recurring human, animal, creature, spirit, and named companion in its own characters[] item with its own stable ID and identity portrait. Never merge a companion into another character's portrait or consistency prompt.
- Character reference_prompt must describe a clean waist-up three-quarter identity portrait with a large readable face and exact wardrobe motifs; consistency_prompt repeats exact immutable traits, not a fixed pose, emotion, background or screen position. Keep dynamic state in shot/boundary fields. Structured location/prop fields describe reusable geometry and appearance; standalone reference_prompt instructions (empty set, isolated object) must not leak into populated frames.
- Define only canonical locations, scenes, and important props that actually appear in at least one shot. Reuse their stable IDs instead of redescribing or redesigning them in each shot. Every shot's visual_description must explicitly name its canonical location or scene so a bridge, shrine, room, or time change cannot be hidden behind the wrong scene_id.
- Produce exactly {shot_count + 1} boundary frames. Boundary N is the first frame of Shot N+1. It is also the preceding shot's exact final frame only when that preceding shot explicitly uses `continuity_mode: match_action` or `environment_reveal`. An ordinary continuous-space cut may change composition and must not pretend to share exact pixels.
- Use `environment_reveal` only for an explicitly motivated continuous in-shot change of environment (for example a dream veil revealing reality). Keep the same actor(s), pose trajectory, framing and camera axis; arrive completely at the next location before a cut to its pixel-identical anchor. Never use it for a normal location change or to hide a missing action/reaction. The following shot must retain exactly the same cast; transition_out must be cut, not fade.
- For `match_action`, copy one identical action-state sentence into the preceding shot.exit_state, next shot.entry_state, and shared boundary.action_state; the preceding video_prompt must visibly perform and reach it. The final shot.exit_state and final boundary.action_state must likewise be identical and visibly reached by its video_prompt.
- Use `cut` for a planned match-action or ordinary continuous-space boundary. Use `fade` for a real location/time change; the outgoing shot then ends naturally without being forced into the next scene.
- Every shot lasts 4-6 seconds, has real subject/camera motion, and progresses causally from its entry boundary toward its exit boundary.
- `characters_present` is mandatory for every shot. Use stable character IDs from `characters`; use an empty array for environment, prop, or insert shots with no visible people.
- Never clone a character. A shot must show exactly one visual instance of each ID in `characters_present`, and no other people.
- Keep spoken lines short enough for unhurried natural delivery: across dialogue plus narration, use no more than `duration_seconds * 5` Chinese characters or `duration_seconds * 2.7` English words, and preferably leave 0.25 seconds of breathing room. Copy exact dialogue into shot.dialogue and voice_lines. Use native diction for the requested language, never a foreign-accent instruction.
- Write video_prompt, camera movement, framing, ambience, SFX, and music direction in English; preserve dialogue verbatim in its requested language.
- Each H3 video_prompt describes one continuous I2VA shot: the named entry state, immutable subject/world/prop identity, observable subject/environment motion, facial expression, and the named exit state.
- Express camera motion as a natural action with motion type, amplitude, and speed where meaningful, not as stacked keywords.
- camera_movement and video_prompt describe physical motion inside one continuous H3 clip. Never put an edit such as cut, fade, dissolve, or transition inside them; edits belong only in transition_out.
- Preserve physical screen direction explicitly (`left-to-right`, `right-to-left`, or a stable axis). Never replace a declared lateral movement with vague `front` direction.
- Never put mutually cancelling causal actions in one shot, such as insert-then-remove, open-then-close, or pick-up-then-drop, unless the supplied story explicitly requires both and the final state remains unambiguous.
- Define one global ambience bed and one global music motif. Every shot continues them unless the story explicitly motivates a change; include precise physical SFX without overpowering speech.
- Prefer one consistent off-screen narrator for exposition. Keep on-screen dialogue sparse so the plot remains understandable even if a native generated voice is rejected in review.
- Do not add subtitles, logos, watermarks, or on-screen text.
- Return JSON matching this schema: {json.dumps(schema, ensure_ascii=False)}

USER-SUPPLIED MATERIAL:
{source or '[See the attached user-supplied reference image(s). Describe and preserve their important visual facts.]'}
"""


def _planner_repair_prompt(
    plan: dict[str, Any],
    *,
    validation_error: str,
    shot_count: int,
) -> str:
    return f"""Repair the production-plan JSON below and return the complete corrected object.
Preserve its premise, story beats, exact character appearance, language, visual style, dialogue, and narration.
Change only what is needed to resolve the validation error and make all machine references internally consistent.

Hard constraints:
- Keep exactly {shot_count} shots and exactly {shot_count + 1} ordered boundary frames.
- The shots must visibly cover setup -> obstacle -> action -> payoff in order, with the final shot showing the payoff. Use those exact English stage names in shot.story_beat.
- Every scene_id must name one item in scenes.
- Every location_id must name one item in locations.
- Every prop_id must name one fully described item in props. A bridge, building, road, or room belongs in location/set dressing unless it is a genuinely handled story prop.
- Every character reference must name one item in characters.
- scenes.shot_numbers must assign each shot exactly once.
- Every recurring character must actually appear in at least one shot. Put every causal story object in the relevant shot.prop_ids; redundant unused prop cards are discarded by the compiler. Keep narration and dialogue short enough for natural unhurried delivery.
- For an ordinary cut, preserve location, axis, cast, and prop identity without forcing identical composition. For `match_action`, the previous exit_state, next entry_state, and shared boundary.action_state must be identical, and the preceding video_prompt must visibly reach that state. The final shot.exit_state and final boundary.action_state must also be identical and visibly reached.
- Every `scene_change` shot must also provide `terminal_frame_prompt`: a positive-only description of that shot's final composition in its current scene. Describe only what is visible in that terminal frame; never name the following location or list forbidden objects. This supplies an independent last-frame anchor before the edit changes scenes.
- Write H3 visual instructions as positive, observable action and composition. Do not seed unwanted concepts by naming absent locations, props, costumes, plants, buildings, or transformations in a negative list.
- A scene's location must match its explicit structure: a shared broad region such as mountain/summit does not make a bridge and shrine the same location.
- Remove mutually cancelling actions such as insert-then-remove when they contradict the intended final payoff.
- Do not delete the setup, obstacle, cooperative action, or visible payoff merely to satisfy validation.

Validation error:
{validation_error}

Current plan JSON:
{json.dumps(plan, ensure_ascii=False, separators=(',', ':'))}
"""


def _stage_source_images(workspace_root: Path, images: list[dict[str, Any]]) -> list[Any]:
    if not isinstance(images, list) or len(images) > 4:
        raise ValueError("source_images must contain at most four images.")
    staged = []
    try:
        for index, item in enumerate(images, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"source image {index} must be an object.")
            name = Path(str(item.get("name") or f"source-{index}.png")).name
            content_type = str(item.get("content_type") or "application/octet-stream")
            raw = str(item.get("data_base64") or "")
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"source image {index} is not valid base64.") from exc
            staged.append(
                stage_upload(
                    workspace_root,
                    asset_type="reference",
                    filename=name,
                    content_type=content_type,
                    declared_length=len(data),
                    stream=BytesIO(data),
                )
            )
        return staged
    except Exception:
        for item in staged:
            item.path.unlink(missing_ok=True)
        raise


def _plan_id(value: Any, field: str) -> str:
    identifier = str(value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", identifier):
        raise ValueError(f"{field} must be a stable lowercase ID.")
    return identifier


def _canonical_plan_id(value: Any, fallback: str) -> str:
    """Repair a planner-authored label into a stable internal identifier.

    Small local planners occasionally emit a Chinese label, spaces, or punctuation
    even when the JSON schema asks for an ASCII identifier.  Rejecting the whole
    plan wastes a long local inference.  Definition IDs are therefore normalized
    deterministically while all references are still resolved fail-closed through
    the alias maps below.
    """

    raw = str(value or "").strip().lower()
    identifier = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:64].rstrip("-")
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", identifier or ""):
        return identifier
    return _plan_id(fallback, "generated fallback ID")


def _register_plan_aliases(
    aliases: dict[str, str],
    canonical: str,
    *values: Any,
) -> None:
    for value in (*values, canonical):
        key = str(value or "").strip().casefold()
        if key:
            existing = aliases.get(key)
            if existing is not None and existing != canonical:
                raise ValueError(f"Ambiguous local-plan identifier alias: {value}.")
            aliases[key] = canonical


def _ascii_plan_alias(value: Any) -> str:
    """Return the planner's ASCII identifier signal without guessing names.

    Qwen occasionally appends a single CJK character to an otherwise valid
    romanized identifier (for example ``shuow极`` instead of ``shuowei``).
    Exact localized names remain aliases in their own right; this reduced form
    is used only by the narrowly bounded, unique-prefix recovery below.
    """

    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().casefold())


def _resolve_plan_id(value: Any, aliases: dict[str, str], field: str) -> str:
    key = str(value or "").strip().casefold()
    resolved = aliases.get(key)
    if resolved is not None:
        return resolved

    # Recover only a unique, near-complete ASCII prefix.  This covers the
    # common mixed-script suffix corruption without turning fuzzy matching
    # into a way to silently bind a shot to the wrong character or prop.
    reduced = _ascii_plan_alias(key)
    candidates: set[str] = set()
    if len(reduced) >= 5:
        for alias, canonical in aliases.items():
            candidate = _ascii_plan_alias(alias)
            if not candidate:
                continue
            shorter = min(len(reduced), len(candidate))
            if (
                shorter >= 5
                and abs(len(reduced) - len(candidate)) <= 2
                and (candidate.startswith(reduced) or reduced.startswith(candidate))
            ):
                candidates.add(canonical)
    if len(candidates) == 1:
        return next(iter(candidates))
    raise ValueError(f"{field} references an unknown identifier: {value}.")


def _resolve_plan_id_list(
    value: Any,
    aliases: dict[str, str],
    field: str,
    *,
    maximum: int,
) -> list[str]:
    raw_values = _string_list(value, field, maximum=maximum)
    result: list[str] = []
    for raw in raw_values:
        resolved = _resolve_plan_id(raw, aliases, field)
        if resolved not in result:
            result.append(resolved)
    return result


def _planner_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return None


def _string_list(value: Any, field: str, *, maximum: int = 32) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array.")
    result: list[str] = []
    for raw in value:
        item = str(raw or "").strip()
        if not item:
            raise ValueError(f"{field} cannot contain blank values.")
        if item not in result:
            result.append(item)
    if len(result) > maximum:
        raise ValueError(f"{field} cannot contain more than {maximum} values.")
    return result


def _synthesized_location_from_scene(
    raw_scene: dict[str, Any],
    identifier: str,
) -> dict[str, Any]:
    """Compile a missing location card from one already-complete scene card."""

    scene_name = _text(raw_scene.get("name"), f"scene {identifier} name", 200)
    description = _text(
        raw_scene.get("description"), f"scene {identifier} description", 5000
    )
    reference_prompt = str(raw_scene.get("reference_prompt") or "").strip() or description
    return {
        "id": identifier,
        "name": str(raw_scene.get("location_name") or identifier).strip() or identifier,
        "description": description,
        "geography": f"Canonical geography of {scene_name}: {description}",
        "architecture": description,
        "time_of_day": _text(raw_scene.get("time_of_day"), f"scene {identifier} time_of_day", 500),
        "weather": _text(raw_scene.get("weather"), f"scene {identifier} weather", 500),
        "lighting": _text(raw_scene.get("lighting"), f"scene {identifier} lighting", 1000),
        "atmosphere": str(raw_scene.get("story_purpose") or description).strip(),
        "scale": "scene scale",
        "palette": [],
        "set_dressing": [scene_name],
        "continuity_notes": _text(
            raw_scene.get("continuity_notes"),
            f"scene {identifier} continuity_notes",
            3000,
        ),
        "reference_prompt": reference_prompt,
        "negative_prompt": _text(
            raw_scene.get("negative_prompt"),
            f"scene {identifier} negative_prompt",
            3000,
        ),
        "reference_candidate_ids": [],
        "updated_utc": "",
    }


def _reconcile_scene_location_conflicts(
    worlds: dict[str, Any],
    scenes_by_id: dict[str, dict[str, Any]],
    shots: list[dict[str, Any]],
) -> None:
    """Split a scene from a location it visibly contradicts."""

    locations = worlds.get("locations", [])
    locations_by_id = {
        str(item.get("id") or ""): item
        for item in locations
        if isinstance(item, dict)
    }
    for shot in shots:
        scene = scenes_by_id.get(str(shot.get("scene_id") or ""))
        if scene is None:
            continue
        location = locations_by_id.get(str(scene.get("location_id") or ""), {})
        location_text = " ".join(
            str(location.get(field) or "")
            for field in ("id", "name", "description", "reference_prompt")
        )
        visual_text = " ".join(
            str(shot.get(field) or "")
            for field in ("visual_description", "image_prompt", "video_prompt", "entry_state", "exit_state")
        )
        location_terms = _explicit_location_terms(location_text)
        shot_terms = _explicit_location_terms(visual_text)
        location_structures = _structural_location_terms(location_text)
        shot_structures = _structural_location_terms(visual_text)
        structural_conflict = bool(
            location_structures
            and shot_structures
            and not (location_structures & shot_structures)
        )
        if (
            not shot_terms
            or not location_terms
            or (not structural_conflict and bool(shot_terms & location_terms))
        ):
            continue
        matching_locations = [
            item
            for item in locations
            if isinstance(item, dict)
            and str(item.get("id") or "") != str(location.get("id") or "")
            and (
                _structural_location_terms(
                    " ".join(
                        str(item.get(field) or "")
                        for field in ("id", "name", "description", "reference_prompt")
                    )
                )
                & shot_structures
                or _explicit_location_terms(
                    " ".join(
                        str(item.get(field) or "")
                        for field in ("id", "name", "description", "reference_prompt")
                    )
                )
                & shot_terms
            )
        ]
        if len(matching_locations) == 1:
            scene["location_id"] = str(matching_locations[0]["id"])
            continue
        base = f"{scene.get('id') or 'scene'}-location"
        identifier = _canonical_plan_id(base, f"location-{len(locations) + 1}")
        existing = locations_by_id.get(identifier)
        if existing is None:
            synthesized = _synthesized_location_from_scene(scene, identifier)
            # Use the longest explicit anchor as a human-readable location name
            # while retaining the full scene reference/continuity facts.
            folded_visual = visual_text.casefold()
            synthesized["name"] = min(
                shot_terms,
                key=lambda item: (folded_visual.find(item), -len(item), item),
            )
            locations.append(synthesized)
            locations_by_id[identifier] = synthesized
        scene["location_id"] = identifier


def _normalize_world_plan(
    plan: dict[str, Any],
    characters: list[dict[str, Any]],
    character_aliases: dict[str, str],
    shot_count: int,
) -> tuple[
    dict[str, Any],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, str],
]:
    raw_locations = plan.get("locations")
    raw_scenes = plan.get("scenes")
    raw_props = plan.get("props")
    if not isinstance(raw_locations, list) or not raw_locations:
        raise ValueError("Local planner must define at least one canonical location.")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        raise ValueError("Local planner must define at least one canonical scene.")
    if not isinstance(raw_props, list):
        raise ValueError("Local planner props must be an array.")
    character_ids = {str(item["id"]) for item in characters}
    for item in characters:
        _register_plan_aliases(
            character_aliases,
            str(item["id"]),
            item.get("name"),
        )
    locations: list[dict[str, Any]] = []
    location_ids: set[str] = set()
    location_aliases: dict[str, str] = {}
    for index, raw in enumerate(raw_locations[:6], start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Location {index} is not an object.")
        identifier = _canonical_plan_id(raw.get("id"), f"location-{index}")
        if identifier in location_ids:
            raise ValueError(f"Duplicate location ID: {identifier}.")
        location_ids.add(identifier)
        _register_plan_aliases(
            location_aliases,
            identifier,
            raw.get("id"),
            raw.get("name"),
        )
        locations.append(
            {
                "id": identifier,
                "name": _text(raw.get("name"), f"location {identifier} name", 200),
                "description": _text(raw.get("description"), f"location {identifier} description", 5000),
                "geography": _text(raw.get("geography"), f"location {identifier} geography", 2000),
                "architecture": _text(raw.get("architecture"), f"location {identifier} architecture", 2000),
                "time_of_day": _text(raw.get("time_of_day"), f"location {identifier} time_of_day", 500),
                "weather": _text(raw.get("weather"), f"location {identifier} weather", 500),
                "lighting": _text(raw.get("lighting"), f"location {identifier} lighting", 1000),
                "atmosphere": _text(raw.get("atmosphere"), f"location {identifier} atmosphere", 1000),
                "scale": _text(raw.get("scale"), f"location {identifier} scale", 500),
                "palette": _string_list(raw.get("palette"), f"location {identifier} palette", maximum=12),
                "set_dressing": _string_list(raw.get("set_dressing"), f"location {identifier} set_dressing", maximum=20),
                "continuity_notes": _text(raw.get("continuity_notes"), f"location {identifier} continuity_notes", 3000),
                "reference_prompt": _text(raw.get("reference_prompt"), f"location {identifier} reference_prompt", 8000),
                "negative_prompt": _text(raw.get("negative_prompt"), f"location {identifier} negative_prompt", 3000),
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        )
    props: list[dict[str, Any]] = []
    prop_ids: set[str] = set()
    prop_aliases: dict[str, str] = {}
    for index, raw in enumerate(raw_props[:24], start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Prop {index} is not an object.")
        identifier = _canonical_plan_id(raw.get("id"), f"prop-{index}")
        if identifier in prop_ids:
            raise ValueError(f"Duplicate prop ID: {identifier}.")
        prop_ids.add(identifier)
        _register_plan_aliases(
            prop_aliases,
            identifier,
            raw.get("id"),
            raw.get("name"),
        )
        owners = _resolve_plan_id_list(
            raw.get("owner_character_ids"),
            character_aliases,
            f"prop {identifier} owners",
            maximum=12,
        )
        unknown_owners = set(owners) - character_ids
        if unknown_owners:
            raise ValueError(f"Prop {identifier} references unknown characters: {', '.join(sorted(unknown_owners))}.")
        props.append(
            {
                "id": identifier,
                "name": _text(raw.get("name"), f"prop {identifier} name", 200),
                "description": _text(raw.get("description"), f"prop {identifier} description", 5000),
                "appearance": _text(raw.get("appearance"), f"prop {identifier} appearance", 3000),
                "scale": _text(raw.get("scale"), f"prop {identifier} scale", 500),
                "condition": _text(raw.get("condition"), f"prop {identifier} condition", 1000),
                "handling_notes": _text(raw.get("handling_notes"), f"prop {identifier} handling_notes", 3000),
                "materials": _string_list(raw.get("materials"), f"prop {identifier} materials", maximum=12),
                "palette": _string_list(raw.get("palette"), f"prop {identifier} palette", maximum=12),
                "owner_character_ids": owners,
                "continuity_notes": _text(raw.get("continuity_notes"), f"prop {identifier} continuity_notes", 3000),
                "reference_prompt": _text(raw.get("reference_prompt"), f"prop {identifier} reference_prompt", 8000),
                "negative_prompt": _text(raw.get("negative_prompt"), f"prop {identifier} negative_prompt", 3000),
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        )
    scenes: list[dict[str, Any]] = []
    scene_ids: set[str] = set()
    scene_aliases: dict[str, str] = {}
    for index, raw in enumerate(raw_scenes[:12], start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Scene {index} is not an object.")
        identifier = _canonical_plan_id(raw.get("id"), f"scene-{index}")
        if identifier in scene_ids:
            raise ValueError(f"Duplicate scene ID: {identifier}.")
        scene_ids.add(identifier)
        _register_plan_aliases(
            scene_aliases,
            identifier,
            raw.get("id"),
            raw.get("name"),
        )
        raw_location_id = str(raw.get("location_id") or "").strip()
        if not raw_location_id:
            raise ValueError(f"Scene {identifier} location_id cannot be blank.")
        try:
            location_id = _resolve_plan_id(
                raw_location_id,
                location_aliases,
                f"scene {identifier} location_id",
            )
        except ValueError:
            # A repaired planner often introduces the correct new scene but
            # forgets to duplicate its facts into locations[]. Preserve the
            # scene's own canonical world facts instead of spending another
            # model pass or falsely assigning it to the preceding location.
            location_id = _canonical_plan_id(
                raw_location_id,
                f"location-{len(locations) + 1}",
            )
            if location_id in location_ids:
                raise
            synthesized = _synthesized_location_from_scene(raw, location_id)
            locations.append(synthesized)
            location_ids.add(location_id)
            _register_plan_aliases(
                location_aliases,
                location_id,
                raw_location_id,
                synthesized.get("name"),
            )
        if location_id not in location_ids:
            raise ValueError(f"Scene {identifier} references unknown location {location_id}.")
        # Cast, props, and shot indexes are denormalized timeline indexes and
        # are compiled from authoritative shot rows below.
        cast_ids: list[str] = []
        used_props: list[str] = []
        numbers = raw.get("shot_numbers")
        if not isinstance(numbers, list):
            raise ValueError(f"Scene {identifier} shot_numbers must be an array.")
        # This redundant planner field is replaced from shots[].scene_id after
        # the authoritative shot rows are normalized.
        shot_numbers = sorted(
            {
                value
                for value in (_planner_integer(item) for item in numbers)
                if value is not None and 1 <= value <= shot_count
            }
        )
        scenes.append(
            {
                "id": identifier,
                "name": _text(raw.get("name"), f"scene {identifier} name", 200),
                "description": _text(raw.get("description"), f"scene {identifier} description", 5000),
                "location_id": location_id,
                "story_purpose": _text(raw.get("story_purpose"), f"scene {identifier} story_purpose", 2000),
                "time_of_day": _text(raw.get("time_of_day"), f"scene {identifier} time_of_day", 500),
                "weather": _text(raw.get("weather"), f"scene {identifier} weather", 500),
                "lighting": _text(raw.get("lighting"), f"scene {identifier} lighting", 1000),
                "cast_character_ids": cast_ids,
                "prop_ids": used_props,
                "shot_numbers": shot_numbers,
                "continuity_notes": _text(raw.get("continuity_notes"), f"scene {identifier} continuity_notes", 3000),
                "reference_prompt": str(raw.get("reference_prompt") or "").strip(),
                "negative_prompt": _text(raw.get("negative_prompt"), f"scene {identifier} negative_prompt", 3000),
                "reference_candidate_ids": [],
                "updated_utc": "",
            }
        )
    worlds = {
        "version": 1,
        "locations": locations,
        "scenes": scenes,
        "props": props,
        "continuity_rules": [
            "Use the same locked location geometry, lighting, palette, and set dressing in every shot assigned to a scene.",
            "Keep every named prop's shape, scale, material, condition, owner, and screen-side placement stable.",
            "A match-action boundary is one shared deterministic image: previous-shot final frame equals next-shot first frame; ordinary cuts keep scene and axis locks without forcing the same composition.",
        ],
        "updated_utc": "",
    }
    return (
        worlds,
        {item["id"]: item for item in scenes},
        {item["id"]: item for item in props},
        scene_aliases,
        prop_aliases,
    )


def _normalized_shot_durations(shots: list[Any], target_seconds: int) -> list[float]:
    requested: list[float] = []
    for raw in shots:
        value = raw.get("duration_seconds") if isinstance(raw, dict) else 5.0
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 5.0
        requested.append(max(4.0, min(6.0, number)))
    scale = target_seconds / sum(requested)
    result = [max(4.0, min(6.0, round(value * scale, 2))) for value in requested]
    residual = round(target_seconds - sum(result), 2)
    direction = 1.0 if residual > 0 else -1.0
    while abs(residual) >= 0.01:
        changed = False
        for index in range(len(result) - 1, -1, -1):
            capacity = (6.0 - result[index]) if direction > 0 else (result[index] - 4.0)
            amount = min(abs(residual), capacity, 0.25)
            if amount <= 0:
                continue
            result[index] = round(result[index] + direction * amount, 2)
            residual = round(residual - direction * amount, 2)
            changed = True
            if abs(residual) < 0.01:
                break
        if not changed:
            break
    return result


def _story_beat_stage(value: Any) -> str:
    normalized = str(value or "").strip().casefold()
    aliases = {
        "setup": ("setup", "开场", "建立", "目标"),
        "obstacle": ("obstacle", "冲突", "障碍", "危机"),
        "action": ("action", "行动", "反击", "解决"),
        "payoff": ("payoff", "结果", "回报", "结局", "高潮"),
    }
    matches = [stage for stage, terms in aliases.items() if any(term in normalized for term in terms)]
    return matches[0] if len(matches) == 1 else ""


def _speech_seconds(value: Any) -> float:
    text = str(value or "")
    cjk_count = len(re.findall(r"[\u3400-\u9fff\uf900-\ufaff]", text))
    latin_words = len(re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", text))
    return (cjk_count / 5.0) + (latin_words / 2.7)


def _required_recurring_character_names(source: Any) -> list[str]:
    """Extract only explicitly named companion/character quotes from source.

    This is intentionally narrower than generic named-entity recognition: it
    prevents a named animal or spirit from being merged into the human cast
    lock without mistaking every quoted object or title for a character.
    """

    text = str(source or "")
    result: list[str] = []
    markers = (
        "伙伴", "角色", "主角", "宠物", "灵兽", "神兽", "动物", "精灵",
        "companion", "character", "protagonist", "pet", "creature", "spirit", "animal",
    )
    previous_quote_end = 0
    for match in re.finditer(r"[“\"]([^”\"\r\n]{1,32})[”\"]", text):
        context = text[max(previous_quote_end, match.start() - 40):match.start()].casefold()
        name = match.group(1).strip()
        if name and any(marker in context for marker in markers) and name not in result:
            result.append(name)
        previous_quote_end = match.end()
    return result


def _semantic_story_tokens(value: Any) -> set[str]:
    text = str(value or "").casefold()
    tokens = {
        word
        for word in re.findall(r"[a-z0-9]+", text)
        if len(word) >= 4 and word not in {"with", "from", "into", "then", "that", "this", "shot"}
    }
    for sequence in re.findall(r"[㐀-鿿豈-﫿]{2,}", text):
        tokens.update(sequence[index:index + 2] for index in range(len(sequence) - 1))
    return tokens


def _scene_anchor_tokens(*values: Any) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        text = str(value or "").casefold()
        tokens.update(
            word
            for word in re.findall(r"[a-z0-9]+", text)
            if len(word) >= 4 and word not in {"scene", "location", "interior", "exterior"}
        )
        for sequence in re.findall(r"[㐀-鿿豈-﫿]{2,}", text):
            tokens.update(sequence[index:index + 2] for index in range(len(sequence) - 1))
    return tokens


_LOCATION_TERMS = {
    "山门", "石桥", "桥", "祠堂", "寺庙", "神殿", "村庄", "山顶", "山脚",
    "房间", "卧室", "厨房", "教室", "办公室", "走廊", "庭院", "屋顶", "街道",
    "森林", "树林", "洞穴", "河岸", "海边", "广场", "车站", "站台",
    "gate", "bridge", "shrine", "temple", "village", "summit", "foothill", "room",
    "bedroom", "kitchen", "classroom", "office", "corridor", "courtyard", "rooftop",
    "street", "forest", "cave", "riverbank", "beach", "square", "station", "platform",
}


def _explicit_location_terms(value: Any) -> set[str]:
    text = str(value or "").casefold()
    return {term for term in _LOCATION_TERMS if term in text}


_BROAD_LOCATION_TERMS = {
    "山顶", "山脚", "summit", "foothill",
}


def _structural_location_terms(value: Any) -> set[str]:
    """Return the most specific built/natural place anchors in some text.

    A bridge and a shrine can both be on a summit.  Broad geography therefore
    cannot prove that two visibly different structures are one locked set.
    Removing substring aliases also keeps ``石桥`` from being double-counted
    as both ``石桥`` and ``桥``.
    """

    terms = _explicit_location_terms(value) - _BROAD_LOCATION_TERMS
    return {
        term
        for term in terms
        if not any(term != other and term in other for other in terms)
    }


def _normalize_screen_direction(value: Any, *motion_texts: Any) -> str:
    combined = " ".join(str(item or "") for item in motion_texts).casefold()
    if re.search(r"(?:从(?:画面)?左(?:侧)?向右|由左向右|左(?:侧)?到右(?:侧)?|left(?:\s*-\s*to\s*-\s*|\s+to\s+|\s*-\s*)right)", combined):
        return "left-to-right"
    if re.search(r"(?:从(?:画面)?右(?:侧)?向左|由右向左|右(?:侧)?到左(?:侧)?|right(?:\s*-\s*to\s*-\s*|\s+to\s+|\s*-\s*)left)", combined):
        return "right-to-left"
    return str(value or "").strip()


def _normalize_camera_instruction(camera: Any, video_prompt: Any) -> tuple[str, str]:
    movement = str(camera or "").strip()
    video = str(video_prompt or "").strip()
    edit_pattern = r"(?i)\b(cut|cuts|fade|fades|dissolve|dissolves|transition|transitions)\b"
    if re.search(edit_pattern, movement):
        movement = "static locked camera; action supplies the visual reveal"
    video = re.sub(
        r"(?i)\bthe camera\s+(?:cut|cuts|fade|fades|dissolve|dissolves|transition|transitions)\b[^.!?]*[.!?]?",
        "The camera remains physically continuous while the action changes.",
        video,
    ).strip()
    return movement, video


_CONTRADICTORY_ACTION_PATTERNS = (
    r"(?:插入|插进|装入|放入).{0,24}(?:拔出|取出|拿出)",
    r"(?:打开|推开).{0,24}(?:关闭|关上)",
    r"(?:拾起|捡起|拿起).{0,24}(?:丢下|放下|扔掉)",
    r"\b(?:insert|place|put)\b.{0,80}\b(?:remove|take out|pull out)\b",
    r"\bopen\b.{0,80}\b(?:close|shut)\b",
    r"\b(?:pick up|take)\b.{0,80}\b(?:drop|discard|put down)\b",
)


def _validate_causal_action_contracts(shots: list[dict[str, Any]]) -> None:
    errors: list[str] = []
    for shot in shots:
        # A still first frame must depict one state, not both sides of an
        # insert/remove (or open/close) action.  Do not apply this lexical check
        # across a video timeline: a story may intentionally contain both.
        text = str(shot.get("image_prompt") or "").casefold()
        # Negative constraints describe actions to exclude, not a second
        # action that the still should depict ("insert; never remove").
        text = re.sub(r"(?:不要|不得|禁止|切勿|不再|\bnever\b|\bdo not\b)[^，,。.;；!?！？]*", "", text)
        if any(re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL) for pattern in _CONTRADICTORY_ACTION_PATTERNS):
            errors.append(
                f"Shot {shot['shot_number']} first-frame image contains mutually cancelling actions instead of one visible state"
            )
    if errors:
        raise ValueError("Causal action continuity failed: " + "; ".join(errors) + ".")


def _validate_boundary_motion_contracts(
    shots: list[dict[str, Any]],
    boundaries: list[dict[str, Any]],
) -> None:
    """Bind match-action and terminal keyframes to motion the clip performs."""

    errors: list[str] = []
    for index, shot in enumerate(shots):
        exit_boundary = boundaries[index + 1]
        exact_shared = shot.get("continuity_mode") in {"match_action", "environment_reveal"}
        terminal = index == len(shots) - 1
        if not exact_shared and not terminal:
            continue
        states = [
            str(shot.get("exit_state") or "").strip(),
            str(exit_boundary.get("action_state") or "").strip(),
        ]
        if exact_shared and not terminal:
            states.append(str(shots[index + 1].get("entry_state") or "").strip())
        state_keys = {_h3_voice_text_key(item) for item in states if item}
        if len(state_keys) != 1 or len(states) != len([item for item in states if item]):
            errors.append(
                f"Shot {shot['shot_number']} exact boundary states disagree: {states}"
            )
            continue
        exit_tokens = _semantic_story_tokens(states[0])
        # The planner writes video_prompt in English but the canonical state in
        # the requested project language.  Bind against the visible shot
        # description as well, so a truthful bilingual plan can pass without
        # pretending that lexical overlap is translation.
        performed_tokens = _semantic_story_tokens(
            f"{shot.get('visual_description', '')} {shot.get('video_prompt', '')}"
        )
        minimum = min(2, len(exit_tokens))
        if minimum and len(exit_tokens & performed_tokens) < minimum:
            errors.append(
                f"Shot {shot['shot_number']} visible motion does not perform its exact exit state"
            )
    if errors:
        raise ValueError("Boundary motion continuity failed: " + "; ".join(errors) + ".")


def _rewrite_ambiguous_narration(
    value: Any,
    character_ids: list[str],
    characters_by_id: dict[str, dict[str, Any]],
) -> str:
    text = str(value or "").strip()
    if len(character_ids) <= 1 or not text:
        return text
    visible = [characters_by_id[item] for item in character_ids if item in characters_by_id]
    creature_markers = ("狐", "兽", "宠物", "精灵", "动物", "fox", "creature", "animal", "spirit", "pet")
    creatures = [
        item for item in visible
        if any(marker in f"{item.get('role', '')} {item.get('body_type', '')}".casefold() for marker in creature_markers)
    ]
    humans = [item for item in visible if item not in creatures]
    if len(humans) == 1:
        name = str(humans[0].get("name") or humans[0].get("id") or "").strip()
        text = re.sub(r"[他她]", name, text)
        text = re.sub(r"(?i)\b(?:he|she)\b", name, text)
    if len(creatures) == 1:
        name = str(creatures[0].get("name") or creatures[0].get("id") or "").strip()
        text = text.replace("它", name)
        text = re.sub(r"(?i)\bit\b", name, text)
    return text


def _has_explicit_goal(value: Any) -> bool:
    text = str(value or "").casefold()
    return bool(
        re.search(
            r"(?:必须|需要|得要|得先|想要|试图|为了|打算|才能|要在|赶在|务必|目标|任务|送到|护送|到达|"
            r"\bmust\b|\bneeds? to\b|\bwants? to\b|\btries? to\b|\bhas to\b|\bbefore\b|\bgoal\b|\bmission\b|\bdeliver\w*\b|\breach\w*\b)",
            text,
        )
    )


def _rebalance_shot_durations_for_speech(
    shots: list[dict[str, Any]],
    target_seconds: int,
) -> None:
    """Reallocate the frozen runtime before rejecting otherwise usable prose.

    Small planners often ask for a four-second shot beside a six-second silent
    shot even when the total runtime has enough room.  Quarter-second units
    keep the allocation deterministic.  A 0.25-second tolerance acknowledges
    that the language-rate estimate is not a phoneme-level alignment; lines
    that need more than a six-second H3 clip still fail below.
    """

    if not shots:
        return
    target_units = int(round(float(target_seconds) * 4.0))
    requested_units = [
        int(round(float(str(shot["duration"]).removesuffix("s")) * 4.0))
        for shot in shots
    ]
    minimum_units: list[int] = []
    for shot in shots:
        speech = _speech_seconds(
            f"{shot.get('dialogue', '')} {shot.get('narration', '')}"
        )
        # ceil((speech - 0.25) * 4) without floating-point boundary noise.
        required = math.ceil(max(0.0, speech - 0.250001) * 4.0)
        minimum_units.append(max(16, min(24, required)))
    if sum(minimum_units) > target_units:
        return

    allocated = list(minimum_units)
    remaining = target_units - sum(allocated)
    while remaining:
        deficits = [
            (max(0, requested_units[index] - allocated[index]), -index, index)
            for index in range(len(allocated))
            if allocated[index] < 24
        ]
        if not deficits:
            break
        # Honour the planner's relative pacing first. Once those requests are
        # met, give breathing room to the later action/payoff shots.
        best_deficit = max(item[0] for item in deficits)
        if best_deficit:
            index = max(deficits)[2]
        else:
            index = max(item[2] for item in deficits)
        allocated[index] += 1
        remaining -= 1
    for shot, units in zip(shots, allocated):
        shot["duration"] = f"{units / 4:g}s"


def _complete_spoken_candidate(value: Any, language: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    normalized_language = str(language or "").casefold()
    if normalized_language.startswith("zh"):
        if not re.search(r"[㐀-鿿豈-﫿]", text):
            return ""
        return text if text[-1:] in "。！？" else text.rstrip("，；— ") + "。"
    if not re.search(r"[A-Za-z]", text):
        return ""
    return text if text[-1:] in ".!?" else text.rstrip(",;:- ") + "."


def _compact_narration_for_shot(
    shot: dict[str, Any],
    story_arc: dict[str, Any],
    language: str,
) -> str:
    original = str(shot.get("narration") or "").strip()
    duration = float(str(shot["duration"]).removesuffix("s"))
    dialogue = str(shot.get("dialogue") or "").strip()
    if _speech_seconds(f"{dialogue} {original}") <= duration + 0.250001:
        return original
    stage = _story_beat_stage(shot.get("story_beat"))
    contract = str(story_arc.get(stage) or "")
    contract_tokens = _semantic_story_tokens(contract)
    raw_candidates: list[str] = [
        str(shot.get("visual_description") or ""),
        contract,
    ]
    clauses = [
        item.strip()
        for item in re.split(r"[，。；！？—]+|(?<=[.!?])\s+|[,;:]+", original)
        if item.strip()
    ]
    raw_candidates.extend(clauses)
    raw_candidates.extend(
        "，".join(clauses[index:index + 2])
        for index in range(max(0, len(clauses) - 1))
    )
    candidates: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for raw in raw_candidates:
        candidate = _complete_spoken_candidate(raw, language)
        key = _h3_voice_text_key(candidate)
        if not candidate or key in seen:
            continue
        seen.add(key)
        if _speech_seconds(f"{dialogue} {candidate}") > duration + 0.250001:
            continue
        # The compact sentence must still communicate the declared beat. For
        # setup, the complete visible+spoken shot must retain an explicit goal.
        overlap = contract_tokens & _semantic_story_tokens(candidate)
        minimum = min(2, len(contract_tokens))
        if minimum and len(overlap) < minimum:
            continue
        if stage == "setup" and not _has_explicit_goal(
            f"{shot.get('visual_description', '')} {dialogue} {candidate}"
        ):
            continue
        candidates.append((len(overlap), -len(candidate), candidate))
    if not candidates:
        return original
    return max(candidates)[2]


def _voice_lines_with_narration_rewrites(
    value: Any,
    rewrites: dict[int, tuple[str, str]],
) -> Any:
    if not rewrites or not isinstance(value, list):
        return value
    rows = [dict(item) if isinstance(item, dict) else item for item in value]
    for shot_number, (old, new) in rewrites.items():
        indexes = [
            index for index, item in enumerate(rows)
            if isinstance(item, dict)
            and int(item.get("shot_number") or 0) == shot_number
            and _h3_speaker_key(item.get("speaker")) == "narrator"
            and str(item.get("text") or "").strip()
        ]
        joined = "".join(str(rows[index].get("text") or "") for index in indexes)
        if indexes and _h3_voice_text_key(joined) == _h3_voice_text_key(old):
            rows[indexes[0]]["text"] = new
            for index in indexes[1:]:
                rows[index]["text"] = ""
    return rows


def _validate_story_timeline(
    shots: list[dict[str, Any]],
    *,
    character_ids: set[str],
    story_arc: dict[str, Any] | None = None,
    scenes: dict[str, dict[str, Any]] | None = None,
    locations: dict[str, dict[str, Any]] | None = None,
) -> None:
    stages = [_story_beat_stage(shot.get("story_beat")) for shot in shots]
    required = ("setup", "obstacle", "action", "payoff")
    if any(not stage for stage in stages):
        raise ValueError(
            "Every shot.story_beat must identify exactly one of setup, obstacle, action, or payoff; "
            f"received {stages}."
        )
    if any(stage not in stages for stage in required) or stages != sorted(
        stages, key=required.index
    ):
        raise ValueError(
            "The shot timeline must visibly cover setup -> obstacle -> action -> payoff in that order; "
            f"received {stages}."
        )
    semantic_errors: list[str] = []
    setup_text = " ".join(
        " ".join(str(shot.get(field) or "") for field in ("visual_description", "dialogue", "narration"))
        for shot, stage in zip(shots, stages)
        if stage == "setup"
    )
    declared_setup = str((story_arc or {}).get("setup") or "")
    if story_arc and not _has_explicit_goal(f"{declared_setup} {setup_text}"):
        semantic_errors.append(
            "the setup does not explicitly communicate what the protagonist must do or reach"
        )
    if story_arc:
        for stage in required:
            contract_tokens = _semantic_story_tokens(story_arc.get(stage))
            stage_text = " ".join(
                " ".join(
                    str(shot.get(field) or "")
                    for field in (
                        "visual_description", "image_prompt", "video_prompt",
                        "dialogue", "narration", "entry_state", "exit_state",
                    )
                )
                for shot, shot_stage in zip(shots, stages)
                if shot_stage == stage
            )
            overlap = contract_tokens & _semantic_story_tokens(stage_text)
            minimum = min(2, len(contract_tokens))
            if minimum and len(overlap) < minimum:
                semantic_errors.append(
                    f"The {stage} shots do not visibly express the declared story_arc.{stage}; "
                    f"only semantic anchors {sorted(overlap)} were found."
                )
    if scenes and locations:
        for shot in shots:
            scene = scenes.get(str(shot.get("scene_id") or ""), {})
            location = locations.get(str(scene.get("location_id") or ""), {})
            visual_text = " ".join(
                str(shot.get(field) or "")
                for field in ("visual_description", "image_prompt", "video_prompt", "entry_state", "exit_state")
            )
            location_terms = _explicit_location_terms(
                " ".join(str(location.get(field) or "") for field in ("id", "name", "description", "reference_prompt"))
            )
            shot_terms = _explicit_location_terms(visual_text)
            if shot_terms and location_terms and not (shot_terms & location_terms):
                semantic_errors.append(
                    f"Shot {shot['shot_number']} has spatial anchors {sorted(shot_terms)} that conflict with "
                    f"canonical location {location.get('name') or location.get('id')} {sorted(location_terms)}"
                )
    for shot in shots:
        camera = str(shot.get("camera_movement") or "")
        video = str(shot.get("video_prompt") or "")
        if re.search(r"(?i)\b(cut|cuts|fade|fades|dissolve|dissolves|transition|transitions)\b", camera) or re.search(
            r"(?i)\bcamera\s+(?:cut|cuts|fade|fades|dissolve|dissolves|transition|transitions)\b",
            video,
        ):
            semantic_errors.append(
                f"Shot {shot['shot_number']} describes an edit as camera motion inside one H3 clip"
            )
        narration = str(shot.get("narration") or "")
        if len(shot.get("character_ids") or []) > 1 and re.search(
            r"[他她它]|(?i:\b(?:he|she|it|they)\b)", narration
        ):
            semantic_errors.append(
                f"Shot {shot['shot_number']} uses an ambiguous pronoun in multi-character narration"
            )
    if semantic_errors:
        raise ValueError("Story clarity and shot semantics failed: " + "; ".join(semantic_errors) + ".")
    used_characters = {
        str(character_id) for shot in shots for character_id in shot["character_ids"]
    }
    unused_characters = sorted(character_ids - used_characters)
    if unused_characters:
        raise ValueError(
            "Every recurring character must appear in the canonical shots; "
            f"unused characters={unused_characters}."
        )
    overlong = []
    for shot in shots:
        duration = float(str(shot["duration"]).removesuffix("s"))
        seconds = _speech_seconds(
            f"{shot.get('dialogue', '')} {shot.get('narration', '')}"
        )
        if seconds > duration + 0.250001:
            overlong.append(
                f"Shot {shot['shot_number']} needs about {seconds:.1f}s of natural speech in {duration:g}s"
            )
    if overlong:
        raise ValueError(
            "Spoken lines must fit their shot without robotic rushing: " + "; ".join(overlong) + "."
        )


def _normalize_plan(plan: dict[str, Any], payload: dict[str, Any], shot_count: int) -> dict[str, Any]:
    characters = plan.get("characters")
    shots = plan.get("shots")
    if not isinstance(characters, list) or not characters:
        raise ValueError("Local planner must produce at least one character lock.")
    if not isinstance(shots, list) or len(shots) != shot_count:
        raise ValueError(f"Local planner must produce exactly {shot_count} shots.")
    raw_story_arc = plan.get("story_arc") if isinstance(plan.get("story_arc"), dict) else {}
    normalized_story_arc = {
        key: _text(raw_story_arc.get(key), f"story_arc.{key}", 3000)
        for key in ("setup", "obstacle", "action", "payoff")
    }
    normalized_characters: list[dict[str, Any]] = []
    character_aliases: dict[str, str] = {}
    for index, item in enumerate(characters[:12], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Character {index} is not an object.")
        raw_identifier = str(item.get("id") or "").strip().lower()
        identifier = (
            raw_identifier
            if raw_identifier and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", raw_identifier)
            else f"character-{index}"
        )
        for alias in (str(item.get("id") or "").strip(), str(item.get("name") or "").strip(), identifier):
            if alias:
                character_aliases[alias.casefold()] = identifier
        reference = _text(item.get("reference_prompt"), f"character {index} reference_prompt", 5000)
        consistency = _text(item.get("consistency_prompt"), f"character {index} consistency_prompt", 5000)
        normalized_characters.append(
            {
                "id": identifier,
                "name": _text(item.get("name") or identifier, f"character {index} name", 200),
                "role": str(item.get("role") or "supporting"),
                "age_range": str(item.get("age_range") or "adult"),
                "body_type": str(item.get("body_type") or "proportional"),
                "face": str(item.get("face") or consistency),
                "hair": str(item.get("hair") or consistency),
                "costume": str(item.get("costume") or consistency),
                "personality": str(item.get("personality") or ""),
                "visual_identity": consistency,
                "wardrobe": str(item.get("costume") or consistency),
                "continuity_notes": consistency,
                "reference_prompt": reference,
                "consistency_prompt": consistency,
                "reference_assets": [],
                "negative_drift": [
                    "different face", "face shape drift", "hair change", "costume change",
                    "age change", "body proportion change", "extra accessories",
                ],
            }
        )
    required_character_names = _required_recurring_character_names(
        payload.get("source_text")
    )
    planned_character_names = {
        str(item.get("name") or "").strip().casefold()
        for item in normalized_characters
    }
    missing_named_characters = [
        name for name in required_character_names
        if name.casefold() not in planned_character_names
    ]
    if missing_named_characters:
        raise ValueError(
            "Every explicitly named companion/creature needs its own character identity lock; "
            f"missing characters={missing_named_characters}."
        )
    worlds, scenes_by_id, props_by_id, scene_aliases, prop_aliases = _normalize_world_plan(
        plan, normalized_characters, character_aliases, shot_count
    )
    characters_by_id = {str(item["id"]): item for item in normalized_characters}
    normalized_shots: list[dict[str, Any]] = []
    source_narrations: dict[int, str] = {}
    durations = _normalized_shot_durations(shots, int(payload["target_seconds"]))
    for index, item in enumerate(shots, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Shot {index} is not an object.")
        scene_id = _resolve_plan_id(
            item.get("scene_id"),
            scene_aliases,
            f"shot {index} scene_id",
        )
        scene = scenes_by_id.get(scene_id)
        if scene is None:
            raise ValueError(f"Shot {index} references unknown canonical scene {scene_id}.")
        used_props = _resolve_plan_id_list(
            item.get("prop_ids"),
            prop_aliases,
            f"shot {index} prop_ids",
            maximum=24,
        )
        if set(used_props) - set(props_by_id):
            raise ValueError(f"Shot {index} references an unknown canonical prop.")
        continuity_mode = str(item.get("continuity_mode") or "continuous").strip()
        if continuity_mode not in {"continuous", "match_action", "scene_change", "environment_reveal"}:
            raise ValueError(f"Shot {index} has an invalid continuity_mode.")
        transition_out = str(item.get("transition_out") or "cut").strip()
        if transition_out not in {"cut", "fade"}:
            raise ValueError(f"Shot {index} has an invalid transition_out.")
        shot_character_ids = _normalize_shot_character_ids(
            item,
            normalized_characters,
            aliases=character_aliases,
        )
        camera_movement, video_prompt = _normalize_camera_instruction(
            item.get("camera_movement") or "slow controlled dolly",
            item.get("video_prompt"),
        )
        source_narrations[index] = str(item.get("narration") or "").strip()
        normalized_shots.append(
            {
                "shot_number": index,
                "duration": f"{durations[index - 1]:g}s",
                "camera_movement": _text(camera_movement, f"shot {index} camera", 1000),
                "framing": _text(item.get("framing") or "medium cinematic shot", f"shot {index} framing", 1000),
                "visual_description": _text(item.get("visual_description"), f"shot {index} visual_description", 10_000),
                "image_prompt": _text(item.get("image_prompt"), f"shot {index} image_prompt", 10_000),
                "video_prompt": _text(video_prompt, f"shot {index} video_prompt", 10_000),
                "dialogue": str(item.get("dialogue") or "").strip(),
                "narration": _rewrite_ambiguous_narration(
                    item.get("narration"),
                    shot_character_ids,
                    characters_by_id,
                ),
                "music": str(item.get("music") or "subtle cinematic underscore").strip(),
                "sound_effects": str(item.get("sound_effects") or "natural scene ambience").strip(),
                "story_beat": _text(item.get("story_beat"), f"shot {index} story_beat", 1000),
                "scene_id": scene_id,
                "prop_ids": used_props,
                "continuity_mode": continuity_mode,
                "transition_out": "cut" if index == shot_count else transition_out,
                "screen_direction": _text(
                    _normalize_screen_direction(
                        item.get("screen_direction"),
                        item.get("visual_description"),
                        item.get("image_prompt"),
                        video_prompt,
                        item.get("entry_state"),
                        item.get("exit_state"),
                    ),
                    f"shot {index} screen_direction",
                    500,
                ),
                "camera_axis": _text(item.get("camera_axis"), f"shot {index} camera_axis", 500),
                "entry_state": _text(item.get("entry_state"), f"shot {index} entry_state", 3000),
                "exit_state": _text(item.get("exit_state"), f"shot {index} exit_state", 3000),
                "terminal_frame_prompt": str(item.get("terminal_frame_prompt") or "").strip(),
                "character_ids": shot_character_ids,
                "review_status": "draft",
            }
        )
    _rebalance_shot_durations_for_speech(
        normalized_shots,
        int(payload["target_seconds"]),
    )
    narration_rewrites: dict[int, tuple[str, str]] = {}
    for shot in normalized_shots:
        compacted_narration = _compact_narration_for_shot(
            shot,
            normalized_story_arc,
            str(payload.get("language") or ""),
        )
        shot["narration"] = compacted_narration
        source_narration = source_narrations[int(shot["shot_number"])]
        if compacted_narration != source_narration:
            narration_rewrites[int(shot["shot_number"])] = (
                source_narration,
                compacted_narration,
            )
    _rebalance_shot_durations_for_speech(
        normalized_shots,
        int(payload["target_seconds"]),
    )
    _reconcile_scene_location_conflicts(
        worlds,
        scenes_by_id,
        normalized_shots,
    )
    _validate_causal_action_contracts(normalized_shots)
    used_location_ids = {
        str(scene["location_id"]) for scene in worlds.get("scenes", [])
        if isinstance(scene, dict)
    }
    worlds["locations"] = [
        location for location in worlds.get("locations", [])
        if isinstance(location, dict) and str(location.get("id") or "") in used_location_ids
    ]
    _validate_story_timeline(
        normalized_shots,
        character_ids={str(item["id"]) for item in normalized_characters},
        story_arc=normalized_story_arc,
        scenes=scenes_by_id,
        locations={
            str(item["id"]): item for item in worlds.get("locations", [])
            if isinstance(item, dict)
        },
    )
    # A shot's scene/cast/prop assignment is the canonical timeline. Compile
    # the scene indexes from that single source instead of trusting a second,
    # frequently inconsistent copy emitted by a small local planner.
    for scene in worlds["scenes"]:
        scene["shot_numbers"] = []
        scene["cast_character_ids"] = []
        scene["prop_ids"] = []
    for shot in normalized_shots:
        scene = scenes_by_id[str(shot["scene_id"])]
        scene["shot_numbers"].append(int(shot["shot_number"]))
        for character_id in shot["character_ids"]:
            if character_id not in scene["cast_character_ids"]:
                scene["cast_character_ids"].append(character_id)
        for prop_id in shot["prop_ids"]:
            if prop_id not in scene["prop_ids"]:
                scene["prop_ids"].append(prop_id)
    worlds["scenes"] = [scene for scene in worlds["scenes"] if scene["shot_numbers"]]
    used_prop_ids = {
        str(prop_id) for shot in normalized_shots for prop_id in shot["prop_ids"]
    }
    # Prop cards are denormalized planning inventory. Shots are authoritative:
    # keeping an unused decorative card creates false continuity obligations
    # and repeatedly traps small local planners in pointless repair loops.
    worlds["props"] = [
        prop for prop in worlds["props"] if str(prop["id"]) in used_prop_ids
    ]
    raw_boundaries = plan.get("boundaries")
    if not isinstance(raw_boundaries, list) or len(raw_boundaries) != shot_count + 1:
        raise ValueError(f"Local planner must produce exactly {shot_count + 1} boundary frames.")
    boundary_numbers = [
        _planner_integer(raw.get("boundary_number")) if isinstance(raw, dict) else None
        for raw in raw_boundaries
    ]
    zero_based = list(range(shot_count + 1))
    one_based = list(range(1, shot_count + 2))
    if boundary_numbers != zero_based and boundary_numbers != one_based:
        raise ValueError(
            "Boundary numbers must form one complete ordered 0-based or 1-based sequence; "
            f"received {boundary_numbers}."
        )
    character_ids = {str(item["id"]) for item in normalized_characters}
    boundaries: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_boundaries):
        if not isinstance(raw, dict):
            raise ValueError(f"Boundary {index} must be an object.")
        # Boundary i is the entry state of Shot i+1 (and boundary N is the
        # final state of Shot N). Its machine references are therefore derived
        # from that shot; the planner remains authoritative for the visual and
        # action descriptions.
        authoritative_shot = normalized_shots[min(index, shot_count - 1)]
        scene_id = str(authoritative_shot["scene_id"])
        cast_ids = list(authoritative_shot["character_ids"])
        prop_ids = list(authoritative_shot["prop_ids"])
        boundaries.append(
            {
                "boundary_number": index,
                "boundary_id": f"boundary-{index:03d}",
                "scene_id": scene_id,
                "frame_prompt": _text(raw.get("frame_prompt"), f"boundary {index} frame_prompt", 10_000),
                "action_state": _text(raw.get("action_state"), f"boundary {index} action_state", 3000),
                "character_ids": cast_ids,
                "prop_ids": prop_ids,
                "screen_direction": _text(
                    _normalize_screen_direction(
                        raw.get("screen_direction"),
                        raw.get("frame_prompt"),
                        raw.get("action_state"),
                        authoritative_shot.get("screen_direction"),
                    ),
                    f"boundary {index} screen_direction",
                    500,
                ),
            }
        )
    for index, shot in enumerate(normalized_shots):
        entry = boundaries[index]
        exit_boundary = boundaries[index + 1]
        if entry["scene_id"] != shot["scene_id"]:
            raise ValueError(f"Shot {index + 1} entry boundary must use scene {shot['scene_id']}.")
        if index < shot_count - 1:
            current_scene = scenes_by_id[str(shot["scene_id"])]
            next_scene = scenes_by_id[str(exit_boundary["scene_id"])]
            location_or_time_changed = (
                current_scene["location_id"] != next_scene["location_id"]
                or current_scene["time_of_day"] != next_scene["time_of_day"]
            )
            if location_or_time_changed:
                # Geography changes continuity, not the director's edit choice.
                # A reveal can deliberately hard-cut from a dream to reality.
                # transition_out was already validated (cut/fade) above.
                if shot["continuity_mode"] != "environment_reveal":
                    shot["continuity_mode"] = "scene_change"
            elif shot["continuity_mode"] == "environment_reveal":
                raise ValueError("An environment reveal must visibly arrive at a different location/time.")
            elif shot["continuity_mode"] == "scene_change":
                # A new dramatic beat in the same place/time is a normal cut,
                # not a dissolve that falsely suggests elapsed time.
                shot["transition_out"] = "cut"
                shot["continuity_mode"] = "continuous"
        shot["entry_boundary_id"] = entry["boundary_id"]
        shot["exit_boundary_id"] = exit_boundary["boundary_id"]
        if shot["continuity_mode"] == "scene_change":
            terminal_prompt = str(shot.get("terminal_frame_prompt") or "").strip()
            if not terminal_prompt:
                terminal_prompt = (
                    f"{shot['image_prompt']} Final composition in the same current scene: "
                    f"{shot['exit_state']}. Preserve the established character identity, "
                    "wardrobe, prop identity, architecture, weather, lighting, and camera axis."
                )
            shot["terminal_frame_prompt"] = terminal_prompt
        shot["use_exit_keyframe"] = bool(
            index == shot_count - 1
            or shot["continuity_mode"] == "scene_change"
            or shot["continuity_mode"] == "environment_reveal"
            or (
                shot["transition_out"] == "cut"
                and shot["continuity_mode"] == "match_action"
            )
        )
        if shot["continuity_mode"] == "match_action" and (
            set(exit_boundary["character_ids"]) != set(shot["character_ids"])
            or set(exit_boundary["prop_ids"]) != set(shot["prop_ids"])
        ):
            # The next angle changes visible cast/props, so a pixel-identical
            # match frame would be false. Keep a normal same-scene cut and let
            # the next locked entry frame establish its composition.
            shot["continuity_mode"] = "continuous"
            shot["use_exit_keyframe"] = bool(
                index == shot_count - 1
                or shot["continuity_mode"] == "scene_change"
            )
        if shot["continuity_mode"] == "environment_reveal":
            if index == shot_count - 1 or set(exit_boundary["character_ids"]) != set(shot["character_ids"]):
                raise ValueError("An environment reveal requires the same cast in the following anchored view.")
            if shot["transition_out"] != "cut":
                raise ValueError("An environment reveal finishes inside the generated shot, not in an edit dissolve.")
    _validate_boundary_motion_contracts(normalized_shots, boundaries)
    voice_lines = _normalize_voice_lines(
        _voice_lines_with_narration_rewrites(
            plan.get("voice_lines"),
            narration_rewrites,
        ),
        normalized_shots,
        narrator_voice_style=str(plan.get("narrator_voice_style") or "").strip(),
        language=str(payload.get("language") or ""),
        characters_by_id=characters_by_id,
    )
    sound_cues = _normalize_sound_cues(
        plan.get("sound_cues"),
        normalized_shots,
        ambience_bed=str(plan.get("global_ambience_bed") or "").strip(),
    )
    return {
        "logline": _text(plan.get("logline"), "logline", 1000),
        "story_arc": normalized_story_arc,
        "adaptation": _text(plan.get("adaptation"), "adaptation", 50_000),
        "script": _text(plan.get("script"), "script", 80_000),
        "characters": normalized_characters,
        "worlds": worlds,
        "continuity_plan": {
            "version": 1,
            "boundaries": boundaries,
            "shots": [
                {
                    key: row[key]
                    for key in (
                        "shot_number", "story_beat", "scene_id", "prop_ids",
                        "continuity_mode", "transition_out", "screen_direction", "camera_axis",
                        "entry_state", "exit_state", "entry_boundary_id", "exit_boundary_id",
                        "use_exit_keyframe", "terminal_frame_prompt",
                    )
                }
                for row in normalized_shots
            ],
            "global_audio": {
                "narrator_voice_style": _text(plan.get("narrator_voice_style"), "narrator_voice_style", 1000),
                "ambience_bed": _text(plan.get("global_ambience_bed"), "global_ambience_bed", 3000),
                "music_motif": _text(plan.get("global_music_motif"), "global_music_motif", 3000),
            },
        },
        "consistency_rules": [
            "Shots with visible characters reference-edit the same deterministic cast lock; environment and insert shots do not inject the cast.",
            "Do not change face geometry, hairstyle, age, costume silhouette, palette, or signature accessories.",
            "Show exactly one instance of every character assigned to a shot; never clone identities or add unplanned people.",
            "Reject any candidate with identity drift before edit assembly.",
        ],
        "shots": normalized_shots,
        "voice_lines": voice_lines,
        "sound_cues": sound_cues,
    }


def _write_plan(project_path: Path, payload: dict[str, Any], plan: dict[str, Any]) -> None:
    filenames = (
        "source_brief.md", "adaptation.md", "project_bible.json", "script.md", "characters.json",
        "worlds.json", "continuity_plan.json", "shot_table.csv", "image_prompts.csv",
        "video_prompts.csv", "voice_lines.csv", "sound_plan.csv", "production/audio-policy.json",
    )
    originals = {
        name: (project_path / name).read_bytes() if (project_path / name).is_file() else None
        for name in filenames
    }
    bible = _read_json(project_path / "project_bible.json")
    rights_status = {
        "original": "original",
        "licensed": "licensed",
        "public_domain": "public_domain",
        "authorized_user_material": "authorized",
        "private_study": "unverified",
    }[payload["rights_basis"]]
    rights_evidence = (
        "User confirmed this basis during local-studio intake: "
        f"{payload['rights_basis']} at {payload.get('rights_confirmed_utc') or 'creation time'}."
    )
    bible["creative_direction"] = {
        "visual_style": payload["visual_style"],
        "tone": "cinematic",
        "language": payload["language"],
        "rights_status": rights_status,
    }
    bible["source"] = {
        "title": payload["title"],
        "creator": "user supplied",
        "rights_status": rights_status,
        "license": rights_evidence,
        "rights_evidence": rights_evidence,
        "rights_basis": payload["rights_basis"],
        "use_scope": "local_private" if payload["rights_basis"] == "private_study" else "authorized_adaptation",
        "rights_confirmed_utc": payload.get("rights_confirmed_utc") or "",
        "reference_url": "",
        "notes": (
            "Directing uses the user's signed-in Codex; media generation runs on this machine."
            if payload.get("planner_provider") == "codex_director" else
            "Input remains local; no source material is uploaded to a cloud provider."
        ),
        "book_title": payload.get("book_title", ""),
        "source_images": payload.get("source_images", []),
        "book_author": payload.get("book_author", ""),
        "chapters": payload.get("chapters", ""),
    }
    generation = _generation_settings(
        _generation_profile(payload.get("generation_profile")),
        str(payload["aspect_ratio"]),
    )
    selected_upscaler = payload.get("upscale_model", UPSCALE_MODELS["realesrgan_x2"])
    if selected_upscaler not in UPSCALE_MODELS.values():
        raise ValueError("Unknown frozen visual enhancement recipe")
    generation["upscale_model"] = selected_upscaler
    bible["generation_policy"] = {
        "default_mode": "local_studio",
        "api_is_opt_in": True,
        "planning_model": planning_model(payload),
        "planning_reasoning_effort": CODEX_DIRECTOR_EFFORT if payload.get("planner_provider") == "codex_director" else None,
        "image_model": "Manual web image upload" if payload.get("image_mode") == "manual_gpt" else "FLUX 3 Image Klein distilled INT8",
        "video_model": "MiniMax H3 Base",
        "studio_version": LOCAL_STUDIO_VERSION,
        "generation_profile": generation["profile"],
        "generation_profile_label": generation["label"],
        "generation_dimensions": list(generation["generation_dimensions"]),
        "output_dimensions": list(generation["output_dimensions"]),
        "upscale_model": generation["upscale_model"],
        "upscale_policy": "temporal_relay_x2_then_lanczos_exact_delivery_size" if selected_upscaler == UPSCALE_MODELS["relay_x2"] else "framewise_conservative_x2_then_lanczos_exact_delivery_size",
        "deflicker_strength": 0.35 if payload.get("deflicker_strength") == 0.35 else 0,
        "native_audio_passthrough": True,
        "human_release_review_required": True,
        "continuity_policy": "shared_deterministic_boundary_keyframes_v1",
        "world_lock_policy": "canonical_scene_location_and_prop_reference_latent_v1",
        "audio_continuity_policy": "one_global_ambience_and_music_motif_with_stable_narrator_style",
        "h3_steps": generation["steps"],
        "h3_sampler": generation["sampler"],
        "turbo_lora": generation["turbo_lora"],
        "turbo_profile_experimental": generation["experimental"],
        "shot_cast": [
            {
                "shot_number": int(row["shot_number"]),
                "character_ids": list(row.get("character_ids") or []),
            }
            for row in plan["shots"]
        ],
    }
    bible["story_arc"] = {
        "logline": plan["logline"],
        **plan["story_arc"],
        "clarity_rule": (
            "The sequence must be understandable from visible cause and effect plus sparse narration: "
            "setup -> obstacle -> action -> payoff."
        ),
    }
    turbo_note = (
        f" / {generation['turbo_lora']} (experimental, review against the base profile)"
        if generation["turbo_lora"] else ""
    )
    source_brief = (
        f"# {payload['title']} Source Brief\n\n"
        f"- Rights basis: {payload['rights_basis']}\n"
        f"- Target: {payload['target_seconds']} seconds / {payload['aspect_ratio']} / {payload['language']}\n"
        f"- Local generation: {generation['label']} / "
        f"{generation['generation_dimensions'][0]}x{generation['generation_dimensions'][1]} H3 -> "
        f"{generation['output_dimensions'][0]}x{generation['output_dimensions'][1]} delivery\n"
        f"- H3 sampler: {generation['sampler']} / {generation['steps']} steps{turbo_note}\n"
        f"- Visual style: {payload['visual_style']}\n\n"
        "## Story clarity contract\n\n"
        f"- Logline: {plan['logline']}\n"
        f"- Setup: {plan['story_arc']['setup']}\n"
        f"- Obstacle: {plan['story_arc']['obstacle']}\n"
        f"- Action: {plan['story_arc']['action']}\n"
        f"- Payoff: {plan['story_arc']['payoff']}\n\n"
        "## User-supplied material\n\n" + payload["source_text"] + "\n"
    )
    continuity_boundaries = {
        str(item.get("boundary_id") or ""): item
        for item in plan["continuity_plan"]["boundaries"]
    }
    global_audio = plan["continuity_plan"]["global_audio"]
    changes = {
        "source_brief.md": source_brief,
        "adaptation.md": plan["adaptation"].rstrip() + "\n",
        "project_bible.json": json.dumps(bible, ensure_ascii=False, indent=2) + "\n",
        "script.md": plan["script"].rstrip() + "\n",
        "characters.json": json.dumps(
            {"characters": plan["characters"], "consistency_rules": plan["consistency_rules"]},
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        "worlds.json": json.dumps(plan["worlds"], ensure_ascii=False, indent=2) + "\n",
        "continuity_plan.json": json.dumps(
            plan["continuity_plan"], ensure_ascii=False, indent=2
        ) + "\n",
        "shot_table.csv": _csv_text("shot_table.csv", plan["shots"]),
        "image_prompts.csv": _csv_text(
            "image_prompts.csv",
            [
                {
                    "shot_number": row["shot_number"], "candidate_id": f"local-shot-{row['shot_number']:03d}",
                    "prompt": row["image_prompt"],
                    "reference_assets": (
                        "assets/references/shared-cast-lock_ref_v001.png"
                        if row.get("character_ids") else ""
                    ),
                    "negative_prompt": "identity drift, face change, hair change, costume change, cloned person, duplicate character, unplanned person, static pose, text, watermark",
                    "status": "draft", "selected_asset": "",
                }
                for row in plan["shots"]
            ],
        ),
        "video_prompts.csv": _csv_text(
            "video_prompts.csv",
            [
                {
                    "shot_number": row["shot_number"],
                    "source_image": f"assets/storyboards/shot_{row['shot_number']:03d}_img_v001.png",
                    "prompt": _h3_prompt(
                        row,
                        plan["voice_lines"],
                        language=str(payload["language"]),
                        entry_boundary=continuity_boundaries.get(str(row.get("entry_boundary_id") or "")),
                        exit_boundary=continuity_boundaries.get(str(row.get("exit_boundary_id") or "")),
                        global_audio=global_audio,
                    ), "duration": row["duration"], "status": "draft", "selected_clip": "",
                }
                for row in plan["shots"]
            ],
        ),
        "voice_lines.csv": _csv_text("voice_lines.csv", plan["voice_lines"]),
        "sound_plan.csv": _csv_text("sound_plan.csv", plan["sound_cues"]),
    }
    from mythoframe.speech_pipeline import load_policy, automatic_cast
    previous_audio_policy = load_policy(project_path)
    mode = previous_audio_policy["mode"] if (project_path / "production/audio-policy.json").exists() else payload.get("speech_mode", "native")
    if mode != "native" or (project_path / "production/audio-policy.json").exists():
        defaults = automatic_cast(plan["voice_lines"])
        cast = {speaker: previous_audio_policy["cast"].get(speaker, voice) for speaker, voice in defaults.items()}
        changes["production/audio-policy.json"] = json.dumps(dict(version=1, mode=mode, cast=cast,
            instruct=previous_audio_policy["instruct"]), ensure_ascii=False, indent=2)+"\n"
    with project_lock(project_path):
        try:
            for name, content in changes.items():
                atomic_write_text(project_path / name, content, newline="" if name.endswith(".csv") else None)
            problems = validate_project(project_path)
            if problems:
                raise ValueError("Local plan failed project validation: " + "; ".join(problems))
        except Exception:
            for name, content in originals.items():
                path = project_path / name
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, content)
            raise


def _normalize_voice_lines(
    value: Any,
    shots: list[dict[str, Any]],
    *,
    narrator_voice_style: str = "",
    language: str = "",
    characters_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    raw = value if isinstance(value, list) else []
    supplied_by_shot: dict[int, list[dict[str, Any]]] = {}
    speaker_styles: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            continue
        shot_number = int(item.get("shot_number") or 0)
        if not 1 <= shot_number <= len(shots):
            raise ValueError(
                f"Voice line shot_number must be between 1 and {len(shots)}; got {shot_number}."
            )
        speaker = str(item.get("speaker") or "").strip()
        # Director output can annotate a speaker with an addressee or offscreen
        # direction. That annotation is not a new identity or a dialogue voice.
        speaker = re.sub(r"\s*[（(][^()（）]*[）)]\s*$", "", speaker).strip()
        text = str(item.get("text") or "").strip()
        if _h3_speaker_key(speaker) == "narrator" and characters_by_id:
            shot = shots[shot_number - 1]
            text = _rewrite_ambiguous_narration(
                text,
                list(shot.get("character_ids") or []),
                characters_by_id,
            )
        normalized = {
            "shot_number": shot_number,
            "speaker": speaker,
            "text": text,
            "voice_style": _natural_voice_style(
                item.get("voice_style") or "natural cinematic delivery, non-robotic",
                language,
            ),
        }
        if not normalized["speaker"]:
            raise ValueError(f"Voice line for shot {shot_number} must identify its speaker.")
        supplied_by_shot.setdefault(shot_number, []).append(normalized)
        speaker_styles.setdefault(
            _h3_speaker_key(normalized["speaker"]),
            normalized["voice_style"],
        )
    if narrator_voice_style:
        # The top-level style is the sequence-wide voice bible. Apply it to
        # every narration row so independently generated H3 shots at least
        # receive one stable timbre/delivery instruction.
        speaker_styles["narrator"] = _natural_voice_style(
            narrator_voice_style,
            language,
        )

    planned: list[tuple[int, str, str, str]] = []
    for shot in shots:
        shot_number = int(shot["shot_number"])
        supplied = supplied_by_shot.get(shot_number, [])
        dialogue_rows = [
            item for item in supplied if _h3_speaker_key(item["speaker"]) != "narrator"
        ]
        narration_rows = [
            item for item in supplied if _h3_speaker_key(item["speaker"]) == "narrator"
        ]
        dialogue = str(shot.get("dialogue") or "").strip()
        narration = str(shot.get("narration") or "").strip()
        if dialogue and not dialogue_rows:
            raise ValueError(
                f"Shot {shot_number} has dialogue but no speaker-attributed voice line."
            )
        if not dialogue and dialogue_rows:
            raise ValueError(
                f"Shot {shot_number} has speaker-attributed voice lines but no shot.dialogue."
            )
        if not narration and narration_rows:
            raise ValueError(
                f"Shot {shot_number} has narrator voice lines but no shot.narration."
            )
        if dialogue_rows and _h3_voice_text_key(dialogue) != _h3_voice_text_key(
            "".join(item["text"] for item in dialogue_rows)
        ):
            raise ValueError(
                f"Shot {shot_number} dialogue does not exactly match its ordered speaker voice lines."
            )
        if narration_rows and _h3_voice_text_key(narration) != _h3_voice_text_key(
            "".join(item["text"] for item in narration_rows)
        ):
            raise ValueError(
                f"Shot {shot_number} narration does not exactly match its ordered narrator voice lines."
            )
        for item in dialogue_rows:
            planned.append(
                (
                    shot_number,
                    item["speaker"],
                    item["text"],
                    speaker_styles[_h3_speaker_key(item["speaker"])],
                )
            )
        if narration_rows:
            for item in narration_rows:
                planned.append(
                    (
                        shot_number,
                        "旁白",
                        item["text"],
                        speaker_styles["narrator"],
                    )
                )
        elif narration:
            planned.append(
                (
                    shot_number,
                    "旁白",
                    narration,
                    speaker_styles.get(
                        "narrator", "natural cinematic delivery, non-robotic"
                    ),
                )
            )

    rows: list[dict[str, Any]] = []
    for index, (shot_number, speaker, text, requested_style) in enumerate(planned, start=1):
        rows.append(
            {
                "line_id": index, "shot_number": shot_number,
                "speaker": speaker,
                "text": text,
                "voice_style": requested_style,
                "status": "pending", "audio_asset": "",
            }
        )
    return rows


def _natural_voice_style(value: Any, language: str) -> str:
    style = str(value or "natural cinematic delivery, non-robotic").strip()
    normalized_language = str(language or "").strip().casefold().replace("_", "-")
    if normalized_language.startswith("zh"):
        style = re.sub(
            r"(?i)(?:with\s+)?(?:a\s+)?(?:slight\s+|light\s+|strong\s+)?chinese accent",
            "with natural native Mandarin diction",
            style,
        )
    return style


def _normalize_sound_cues(
    value: Any,
    shots: list[dict[str, Any]],
    *,
    ambience_bed: str = "",
) -> list[dict[str, Any]]:
    raw = value if isinstance(value, list) else []
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        cue_type = str(item.get("cue_type") or "ambience")
        if cue_type not in {"ambience", "music", "sfx"}:
            cue_type = "ambience"
        shot = int(item.get("shot_number") or 0)
        if not 1 <= shot <= len(shots):
            raise ValueError(
                f"Sound cue shot_number must be between 1 and {len(shots)}; got {shot}."
            )
        default_description = (
            ambience_bed
            if cue_type == "ambience" and ambience_bed
            else shots[shot - 1]["sound_effects"]
        )
        rows.append(
            {
                "cue_id": f"local-{shot:03d}-{cue_type}-{index:03d}", "shot_number": shot,
                "cue_type": cue_type,
                "description": str(item.get("description") or default_description),
                "timing": str(item.get("timing") or "throughout shot"),
                "status": "pending", "audio_asset": "",
            }
        )
    present = {int(row["shot_number"]) for row in rows if row["cue_type"] == "ambience"}
    for shot in shots:
        number = int(shot["shot_number"])
        if number not in present:
            rows.append(
                {
                    "cue_id": f"local-{number:03d}-ambience-auto", "shot_number": number,
                    "cue_type": "ambience",
                    "description": ambience_bed or "continuous natural scene ambience",
                    "timing": "throughout shot", "status": "pending", "audio_asset": "",
                }
            )
    return rows


def _h3_prompt(
    shot: dict[str, Any],
    voice_lines: list[dict[str, Any]] | None = None,
    *,
    language: str = "zh-CN",
    entry_boundary: dict[str, Any] | None = None,
    exit_boundary: dict[str, Any] | None = None,
    global_audio: dict[str, Any] | None = None,
) -> str:
    language_tag = _h3_language_tag(language)
    speech: list[str] = []
    current_shot = int(shot.get("shot_number") or 1)
    usable_lines = [
        line
        for line in (voice_lines or [])
        if str(line.get("text") or "").strip()
    ]
    speaker_ids: dict[str, str] = {}
    for line in usable_lines:
        speaker = str(line.get("speaker") or "旁白").strip()
        speaker_ids.setdefault(_h3_speaker_key(speaker), f"S{len(speaker_ids) + 1}")
    current_lines = [
        line
        for line in usable_lines
        if int(line.get("shot_number") or current_shot) == current_shot
    ]

    def fallback_speaker_id(*aliases: str) -> str:
        for alias in aliases:
            key = _h3_speaker_key(alias)
            if key in speaker_ids:
                return speaker_ids[key]
        identifier = f"S{len(speaker_ids) + 1}"
        speaker_ids[_h3_speaker_key(aliases[0])] = identifier
        return identifier

    if current_lines:
        for line in current_lines:
            text = str(line.get("text") or "").strip()
            speaker = str(line.get("speaker") or "旁白").strip()
            speaker_id = speaker_ids[_h3_speaker_key(speaker)]
            style = str(
                line.get("voice_style") or "natural cinematic delivery, non-robotic"
            ).strip()
            # Speaker IDs are assigned once from the canonical cast/voice list.
            # A director may annotate a style with its own S1/S2 prefix; feeding
            # both labels can accidentally swap identities across the episode.
            style = re.sub(r"^S[1-9]\d*\s*[:：-]\s*", "", style, flags=re.IGNORECASE)
            if _h3_speaker_key(speaker) == "narrator":
                speech.append(
                    f"The narrator with the same {style} voice ({speaker_id}) says in an "
                    f"off-screen voiceover: <d>[{language_tag}] {text}</d> while every "
                    "on-screen character's lips remain completely closed."
                )
            else:
                speech.append(
                    f"{speaker}, with the same {style} voice ({speaker_id}), says: "
                    f"<d>[{language_tag}] {text}</d>"
                )
    else:
        if str(shot.get("dialogue") or "").strip():
            dialogue_id = fallback_speaker_id("角色", "character", "lead")
            speech.append(
                f"The speaking character with a stable natural voice ({dialogue_id}) says: "
                f"<d>[{language_tag}] {shot['dialogue'].strip()}</d>"
            )
        if str(shot.get("narration") or "").strip():
            narrator_id = fallback_speaker_id("旁白", "narrator", "narration", "voiceover")
            speech.append(
                f"The narrator with a stable natural voice ({narrator_id}) says in an off-screen "
                f"voiceover: <d>[{language_tag}] {shot['narration'].strip()}</d> while "
                "every on-screen character's lips remain completely closed."
            )
    spoken = " ".join(speech)
    entry = entry_boundary if isinstance(entry_boundary, dict) else {}
    exit_state = exit_boundary if isinstance(exit_boundary, dict) else {}
    audio = global_audio if isinstance(global_audio, dict) else {}
    terminal_action = (
        shot.get("exit_state")
        if str(shot.get("continuity_mode") or "") == "scene_change"
        else exit_state.get("action_state")
    )
    continuity_direction = (
        f"Begin on the exact supplied first-frame state: {entry.get('action_state')}. "
        f"Maintain screen direction {shot.get('screen_direction') or entry.get('screen_direction')} "
        f"and camera axis {shot.get('camera_axis')}. "
        + (
            f"Progressively converge on the exact supplied last-frame state: {terminal_action}. "
            if shot.get("use_exit_keyframe") is True else
            f"End naturally in this scene at: {shot.get('exit_state')}. "
        )
        + "Preserve each assigned actor exactly once, stable wardrobe, planned prop identities, and the same screen direction throughout. "
        + (
            "Only the explicitly described environment transforms; the actor, pose trajectory, framing and face remain continuous. Reach the supplied destination environment before this shot ends."
            if shot.get("continuity_mode") == "environment_reveal" else
            "Keep the established set geometry stable; only perform the explicitly planned object and effect changes."
        )
    )
    # H3 generates every clip independently. Feeding later-story locations or
    # future musical changes into the current clip can leak those visual ideas
    # into I2VA. Keep the audiovisual prompt strictly shot-local; the editor is
    # responsible for cross-shot ambience/music continuity.
    ambience = str(shot.get("sound_effects") or audio.get("ambience_bed") or "")
    music = str(shot.get("music") or audio.get("music_motif") or "")
    if shot.get("use_exit_keyframe") is True:
        duration_value = str(
            shot.get("duration_seconds") or shot.get("duration") or "5"
        ).strip()
        duration_match = re.search(r"\d+(?:\.\d+)?", duration_value)
        duration = float(duration_match.group(0)) if duration_match else 5.0
        frame_count = max(5, round(duration * 24))
        while frame_count % 17 != 5:
            frame_count += 1
        reference_alignment = (
            "How the reference pictures align with the target video — "
            "Picture 1 (from Shot 1) aligns with the 0.00-second mark of the target video; "
            f"Picture 2 (from Shot 1) aligns with the {frame_count / 24:.2f}-second mark "
            "of the target video."
        )
    else:
        reference_alignment = (
            "For the target video, at 0.00 seconds into the target video, <Picture 1> "
            "(from [Shot 1]) is fully referenced."
        )
    return (
        f"{reference_alignment}\n\n"
        f"integrated_multimodal_description: [Shot 1] Story function: {shot.get('story_beat', '')}. "
        f"{shot.get('video_prompt', '')} The shot uses {shot.get('framing', '')}; "
        f"the camera {shot.get('camera_movement', '')}. {continuity_direction} {spoken}\n"
        f"overall_soundscape: {ambience}; natural spatial ambience and believable non-verbal human sounds.\n"
        f"non_diegetic_music: {music}; keep music below speech."
    )


def _h3_speaker_key(value: Any) -> str:
    normalized = str(value or "").strip().casefold()
    if normalized in {"旁白", "narrator", "narration", "voiceover"}:
        return "narrator"
    return normalized


def _h3_voice_text_key(value: Any) -> str:
    return "".join(str(value or "").split())


def _h3_language_tag(value: Any) -> str:
    normalized = str(value or "zh-CN").strip().casefold().replace("_", "-")
    if normalized.startswith("zh") or "chinese" in normalized or "mandarin" in normalized:
        return "Chinese"
    if normalized.startswith("en") or "english" in normalized:
        return "English"
    if normalized.startswith("ja") or "japanese" in normalized:
        return "Japanese"
    if normalized.startswith("ko") or "korean" in normalized:
        return "Korean"
    cleaned = re.sub(r"[^A-Za-z0-9 -]", "", str(value or "").strip())[:40]
    return cleaned or "English"


def _identity_prompt(characters: Any) -> str:
    if not isinstance(characters, list) or not characters:
        raise ValueError("Character locks are required before local shot generation.")
    descriptions = [
        f"{item.get('name')}: {item.get('reference_prompt')}. Immutable identity: {item.get('consistency_prompt')}."
        for item in characters if isinstance(item, dict)
    ]
    count = len(descriptions)
    if count == 1:
        cardinality = (
            "Exactly one person or creature recurring character, centered, single visual instance; "
            "no twins, no clones, no duplicate views, no contact-sheet repetition, no other characters. "
        )
    else:
        cardinality = (
            f"Exactly {count} distinct recurring characters, one visual instance of each, "
            "arranged once from left to right in the listed order; no twins, no clones, no duplicate views, no other characters. "
        )
    return (
        "Cinematic waist-up three-quarter identity portrait on a neutral studio background, clean even lighting, "
        + cardinality
        + "large sharply readable face or creature head, both eyes readable where anatomically applicable, "
        "exact hair/fur/markings, costume neckline and signature accessories visible, natural texture, "
        "no text, no labels, no watermark. "
        + " ".join(descriptions)
    )


def _normalize_shot_character_ids(
    shot: dict[str, Any],
    characters: list[dict[str, Any]],
    *,
    aliases: dict[str, str] | None = None,
) -> list[str]:
    raw = shot.get("characters_present")
    resolved_aliases: dict[str, str] = dict(aliases or {})
    for character in characters:
        character_id = str(character.get("id") or "").strip()
        name = str(character.get("name") or "").strip()
        if character_id:
            resolved_aliases[character_id.casefold()] = character_id
        if name:
            resolved_aliases[name.casefold()] = character_id
    if raw is None:
        return _infer_shot_character_ids(shot, characters)
    if not isinstance(raw, list):
        raise ValueError("shot.characters_present must be an array of stable character IDs.")
    normalized: list[str] = []
    for value in raw:
        requested = str(value or "").strip()
        character_id = resolved_aliases.get(requested.casefold())
        if not character_id:
            raise ValueError(f"Unknown shot character ID: {requested or '<empty>'}.")
        if character_id not in normalized:
            normalized.append(character_id)
    return normalized


def _infer_shot_character_ids(
    shot: dict[str, Any],
    characters: Any,
) -> list[str]:
    searchable = " ".join(
        str(shot.get(field) or "")
        for field in ("visual_description", "image_prompt", "video_prompt", "dialogue", "narration")
    ).casefold()
    result: list[str] = []
    for character in characters if isinstance(characters, list) else []:
        if not isinstance(character, dict):
            continue
        character_id = str(character.get("id") or "").strip()
        name = str(character.get("name") or "").strip()
        if character_id and any(
            token and token.casefold() in searchable for token in (character_id, name)
        ):
            result.append(character_id)
    return result


def _storyboard_prompt(
    shot: dict[str, Any],
    character_ids: list[str],
    characters_by_id: dict[str, dict[str, Any]],
    *,
    frame_role: str = "first",
) -> str:
    if frame_role not in {"first", "final"}:
        raise ValueError("Storyboard frame role must be first or final.")
    visual = str(shot.get("image_prompt") or shot.get("visual_description") or "")
    if not character_ids:
        cast_constraint = (
            "This is an environment, prop, or insert shot with exactly zero visible people and exactly zero visible characters. "
            "Do not show a human, creature, silhouette, reflection, face, body, crowd, clone, or background passerby. "
        )
    else:
        names = [
            str(characters_by_id.get(character_id, {}).get("name") or character_id)
            for character_id in character_ids
        ]
        cast_constraint = (
            f"Show exactly {len(character_ids)} visible recurring {'character' if len(character_ids) == 1 else 'characters'}: "
            + ", ".join(names)
            + ". Use the exact facial identity, hairstyle, body proportions, costume motifs, and accessories from image 1 (the cast reference). "
            "Show each assigned character exactly once; no twins, clones, duplicate views, crowd, or unplanned people. "
        )
    anchors = " ".join(
        str(characters_by_id.get(character_id, {}).get("consistency_prompt") or "")
        for character_id in character_ids
    )
    return (
        cast_constraint
        + ("Identity details that remain unchanged: " + anchors + ". " if anchors else "")
        + f"Render one cinematic {frame_role} frame with physically supported poses, clear hand-object contact, "
        "and readable ground beneath the subject. " + visual
    )


def _stable_plan_seed(project_slug: str, value: Any) -> int:
    payload = json.dumps(
        {"project": project_slug, "value": value},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _world_reference_prompt(
    worlds: dict[str, Any],
    scene_id: str,
    prop_ids: list[str],
) -> str:
    scenes = {
        str(item.get("id") or ""): item
        for item in worlds.get("scenes", [])
        if isinstance(item, dict)
    }
    locations = {
        str(item.get("id") or ""): item
        for item in worlds.get("locations", [])
        if isinstance(item, dict)
    }
    scene = scenes.get(scene_id)
    if scene is None:
        raise ValueError(f"Unknown canonical scene for local world lock: {scene_id or '<blank>'}.")
    location = locations.get(str(scene.get("location_id") or ""))
    if location is None:
        raise ValueError(f"Scene {scene_id} has no canonical location lock.")
    # A set reference is shared by location, not by shot action. Including a
    # carried hero prop or a character's scene description here puts them into
    # the background image and can duplicate them during multi-reference edits.
    return (
        "One cinematic environment identity reference, exactly zero people or creatures, no text. "
        f"Canonical location: {location.get('reference_prompt')}. "
        f"Immutable geometry and lighting: {location.get('continuity_notes')}. "
        "Show an empty, traversable set with readable floor or ground surfaces; carried objects are absent. "
        f"Avoid: {location.get('negative_prompt')}."
    )


def _plan_schema(shot_count: int) -> dict[str, Any]:
    string = {"type": "string"}
    string_list = {"type": "array", "items": string}
    character = {
        "type": "object",
        "properties": {
            key: string for key in (
                "id", "name", "role", "age_range", "body_type", "face", "hair", "costume",
                "personality", "reference_prompt", "consistency_prompt",
            )
        },
        "required": ["id", "name", "role", "age_range", "body_type", "face", "hair", "costume", "personality", "reference_prompt", "consistency_prompt"],
    }
    shot = {
        "type": "object",
        "properties": {
            "camera_movement": string, "framing": string, "visual_description": string,
            "image_prompt": string, "video_prompt": string, "dialogue": string,
            "narration": string, "music": string, "sound_effects": string,
            "story_beat": string, "scene_id": string, "duration_seconds": {"type": "number"},
            "continuity_mode": {"type": "string", "enum": ["continuous", "match_action", "scene_change", "environment_reveal"]},
            "transition_out": {"type": "string", "enum": ["cut", "fade"]},
            "screen_direction": string, "camera_axis": string,
            "entry_state": string, "exit_state": string,
            "terminal_frame_prompt": string,
            "characters_present": string_list,
            "prop_ids": string_list,
        },
        "required": ["camera_movement", "framing", "visual_description", "image_prompt", "video_prompt", "dialogue", "narration", "music", "sound_effects", "story_beat", "scene_id", "duration_seconds", "continuity_mode", "transition_out", "screen_direction", "camera_axis", "entry_state", "exit_state", "terminal_frame_prompt", "characters_present", "prop_ids"],
    }
    location = {
        "type": "object",
        "properties": {
            key: (string_list if key in {"palette", "set_dressing"} else string)
            for key in (
                "id", "name", "description", "geography", "architecture", "time_of_day",
                "weather", "lighting", "atmosphere", "scale", "palette", "set_dressing",
                "continuity_notes", "reference_prompt", "negative_prompt",
            )
        },
        "required": ["id", "name", "description", "geography", "architecture", "time_of_day", "weather", "lighting", "atmosphere", "scale", "palette", "set_dressing", "continuity_notes", "reference_prompt", "negative_prompt"],
    }
    scene = {
        "type": "object",
        "properties": {
            "id": string, "name": string, "description": string, "location_id": string,
            "story_purpose": string, "time_of_day": string, "weather": string,
            "lighting": string, "cast_character_ids": string_list, "prop_ids": string_list,
            "shot_numbers": {"type": "array", "items": {"type": "integer"}},
            "continuity_notes": string, "reference_prompt": string, "negative_prompt": string,
        },
        "required": ["id", "name", "description", "location_id", "story_purpose", "time_of_day", "weather", "lighting", "cast_character_ids", "prop_ids", "shot_numbers", "continuity_notes", "reference_prompt", "negative_prompt"],
    }
    prop = {
        "type": "object",
        "properties": {
            "id": string, "name": string, "description": string, "appearance": string,
            "scale": string, "condition": string, "handling_notes": string,
            "materials": string_list, "palette": string_list, "owner_character_ids": string_list,
            "continuity_notes": string, "reference_prompt": string, "negative_prompt": string,
        },
        "required": ["id", "name", "description", "appearance", "scale", "condition", "handling_notes", "materials", "palette", "owner_character_ids", "continuity_notes", "reference_prompt", "negative_prompt"],
    }
    boundary = {
        "type": "object",
        "properties": {
            "boundary_number": {"type": "integer"}, "scene_id": string,
            "frame_prompt": string, "action_state": string,
            "characters_present": string_list, "prop_ids": string_list,
            "screen_direction": string,
        },
        "required": ["boundary_number", "scene_id", "frame_prompt", "action_state", "characters_present", "prop_ids", "screen_direction"],
    }
    voice = {
        "type": "object",
        "properties": {"shot_number": {"type": "integer"}, "speaker": string, "text": string, "voice_style": string},
        "required": ["shot_number", "speaker", "text", "voice_style"],
    }
    cue = {
        "type": "object",
        "properties": {"shot_number": {"type": "integer"}, "cue_type": {"type": "string", "enum": ["ambience", "music", "sfx"]}, "description": string, "timing": string},
        "required": ["shot_number", "cue_type", "description", "timing"],
    }
    return {
        "type": "object",
        "properties": {
            "logline": string,
            "story_arc": {
                "type": "object",
                "properties": {key: string for key in ("setup", "obstacle", "action", "payoff")},
                "required": ["setup", "obstacle", "action", "payoff"],
            },
            "adaptation": string, "script": string,
            "characters": {"type": "array", "minItems": 1, "maxItems": 12, "items": character},
            "locations": {"type": "array", "minItems": 1, "maxItems": 6, "items": location},
            "scenes": {"type": "array", "minItems": 1, "maxItems": 12, "items": scene},
            "props": {"type": "array", "maxItems": 24, "items": prop},
            "boundaries": {"type": "array", "minItems": shot_count + 1, "maxItems": shot_count + 1, "items": boundary},
            "narrator_voice_style": string,
            "global_ambience_bed": string,
            "global_music_motif": string,
            "shots": {"type": "array", "minItems": shot_count, "maxItems": shot_count, "items": shot},
            "voice_lines": {"type": "array", "items": voice},
            "sound_cues": {"type": "array", "items": cue},
        },
        "required": ["logline", "story_arc", "adaptation", "script", "characters", "locations", "scenes", "props", "boundaries", "narrator_voice_style", "global_ambience_bed", "global_music_motif", "shots", "voice_lines", "sound_cues"],
    }


def _csv_text(filename: str, rows: list[dict[str, Any]]) -> str:
    buffer = StringIO()
    headers = list(CSV_REQUIRED_HEADERS[filename])
    writer = csv.DictWriter(buffer, fieldnames=headers, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in headers})
    return buffer.getvalue()


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def _aspect_ratio(project: Path) -> str:
    bible = _read_json(project / "project_bible.json")
    project_data = bible.get("project", {})
    return str(project_data.get("aspect_ratio") or "16:9") if isinstance(project_data, dict) else "16:9"


def _rights_basis(value: Any) -> str:
    basis = str(value or "").strip()
    allowed = {"original", "licensed", "public_domain", "authorized_user_material", "private_study"}
    if basis not in allowed:
        raise ValueError("rights_basis must confirm original, licensed, public_domain, or authorized_user_material.")
    return basis


def _generation_profile(value: Any) -> str:
    profile = str(value or "balanced").strip().lower()
    if profile not in LOCAL_GENERATION_PROFILES:
        raise ValueError("generation_profile must be turbo, fast, balanced, or quality.")
    return profile


def _generation_settings(profile: str, aspect: str) -> dict[str, Any]:
    if aspect not in LOCAL_OUTPUT_DIMENSIONS:
        raise ValueError("Local generation aspect must be 16:9, 9:16, or 1:1.")
    normalized = _generation_profile(profile)
    spec = LOCAL_GENERATION_PROFILES[normalized]
    return {
        "profile": normalized,
        "label": str(spec["label"]),
        "generation_dimensions": tuple(spec["generation_dimensions"][aspect]),
        "output_dimensions": tuple(LOCAL_OUTPUT_DIMENSIONS[aspect]),
        "upscale_model": UPSCALE_MODELS["realesrgan_x2"],
        "steps": int(spec.get("steps") or 20),
        "sampler": str(spec.get("sampler") or "res_multistep"),
        "sigma_shift_video": float(spec.get("sigma_shift_video") or 0.0),
        "sigma_shift_audio": float(spec.get("sigma_shift_audio") or 0.0),
        "turbo_lora": str(spec.get("turbo_lora") or ""),
        "experimental": bool(spec.get("experimental")),
        "studio_version": LOCAL_STUDIO_VERSION,
    }


def _project_generation_settings(project: Path) -> dict[str, Any]:
    bible = _read_json(project / "project_bible.json")
    policy = bible.get("generation_policy", {}) if isinstance(bible, dict) else {}
    studio_version = int(policy.get("studio_version") or 1) if isinstance(policy, dict) else 1
    if studio_version < 2:
        legacy_dimensions = {
            "16:9": (1344, 768),
            "9:16": (768, 1344),
            "1:1": (768, 768),
        }[_aspect_ratio(project)]
        return {
            "profile": "legacy_native",
            "label": "Legacy native H3",
            "generation_dimensions": legacy_dimensions,
            "output_dimensions": legacy_dimensions,
            "upscale_model": "",
            "steps": 20,
            "sampler": "res_multistep",
            "sigma_shift_video": 0.0,
            "sigma_shift_audio": 0.0,
            "turbo_lora": "",
            "experimental": False,
            "studio_version": 1,
        }
    profile = (
        policy.get("generation_profile")
        if isinstance(policy, dict)
        else "balanced"
    )
    settings = _generation_settings(_generation_profile(profile), _aspect_ratio(project))
    model = policy.get("upscale_model", UPSCALE_MODELS["realesrgan_x2"])
    if model not in UPSCALE_MODELS.values():
        raise ValueError("Unknown frozen project visual enhancement recipe")
    settings["upscale_model"] = model
    strength = policy.get("deflicker_strength", 0)
    if type(strength) not in {int, float} or strength not in {0, 0.35}:
        raise ValueError("Invalid frozen deflicker recipe")
    settings["deflicker_strength"] = strength
    return settings


def _target_seconds(value: Any) -> int:
    number = int(value or 20)
    if number < 10 or number > 90:
        raise ValueError("target_seconds must be between 10 and 90.")
    return number


def _text(value: Any, field: str, maximum: int) -> str:
    text = str(value or "").strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field} must contain between 1 and {maximum} characters.")
    return text
