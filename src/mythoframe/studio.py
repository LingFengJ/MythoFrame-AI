"""Episode workspace: a small product layer over the existing file-first studio."""
from __future__ import annotations

import csv
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any

from mythoframe.jobs import Job, JobStore
from mythoframe.project import project_dir
from mythoframe.media import load_asset_manifest
from mythoframe.storage import atomic_write_text, atomic_copy_file, project_lock, project_revision, assert_project_revision

PLAN_FILES = ("project_bible.json", "characters.json", "worlds.json", "continuity_plan.json",
              "shot_table.csv", "voice_lines.csv", "sound_plan.csv", "script.md")
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def save_json(path: Path, value: Any) -> None:
    content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if path.parent.name == "production":
        with project_lock(path.parent.parent):
            atomic_write_text(path, content)
    else:
        atomic_write_text(path, content)


def rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def plan_digest(project: Path) -> str:
    digest = hashlib.sha256()
    for name in PLAN_FILES:
        digest.update(name.encode())
        path = project / name
        if name in {"characters.json", "worlds.json"} and path.is_file():
            def creative(value):
                if isinstance(value, list):
                    return [creative(item) for item in value]
                if isinstance(value, dict):
                    return {k: creative(v) for k, v in value.items() if k not in {"reference_assets", "selected_reference", "selected_asset"}}
                return value
            digest.update(json.dumps(creative(read_json(path)), sort_keys=True, ensure_ascii=False).encode())
        elif path.suffix == ".csv" and path.is_file():
            digest.update(json.dumps([{k: v for k, v in row.items() if k not in {"status", "review_status", "selected_asset", "selected_clip"}} for row in rows(path)], sort_keys=True, ensure_ascii=False).encode())
        else:
            digest.update(path.read_bytes() if path.is_file() else b"")
    return digest.hexdigest()


def episode_snapshot(root: Path, slug: str) -> dict[str, Any]:
    project = project_dir(root, slug)
    if not project.is_dir():
        raise FileNotFoundError(slug)
    with project_lock(project):
        return _episode_snapshot_locked(root, slug)


def _episode_snapshot_locked(root: Path, slug: str) -> dict[str, Any]:
    project = project_dir(root, slug)
    bible = read_json(project / "project_bible.json")
    brief = read_json(project / "episode_brief.json")
    candidates = load_asset_manifest(project).get("candidates", [])
    continuity = read_json(project / "continuity_plan.json")
    frames = read_json(project / "production" / "frames.json")
    run = read_json(project / "production" / "run.json")
    store = JobStore(root)
    jobs = store.list_jobs(project_slug=slug)
    current_ids = set(run.get("job_ids", []))
    current_jobs = [store.get_job(identifier) for identifier in run.get("job_ids", [])]
    if not current_jobs and run.get("phase") != "manual_images":
        current_jobs = [job for job in jobs if job.state not in TERMINAL][:20]
    if not current_jobs and jobs and run.get("phase") != "manual_images":
        current_jobs = [jobs[0]]
    clips = []
    for shot in rows(project / "shot_table.csv"):
        number = int(shot["shot_number"])
        choices = [c for c in candidates if int(c.get("shot_number") or 0) == number]
        def latest(kind: str) -> dict[str, Any]:
            matching = [c for c in choices if c.get("asset_type") == kind and c.get("status") != "rejected"]
            return max(matching, key=lambda c: (c.get("status") == "selected", int(c.get("version") or 0)), default={})
        frame_set = frames.get("prepared_frames", {}).get(str(number), {})
        video = latest("video_clip")
        clips.append({**shot, "entry": frame_set.get("entry", {}).get("path") or latest("storyboard").get("path", ""),
                      "exit": frame_set.get("exit", {}).get("path", ""), "video": video.get("path", ""),
                      "candidate_id": video.get("candidate_id", ""), "candidates": choices,
                      "continuity": next((r for r in continuity.get("shots", []) if r["shot_number"] == number), {})})
    exports = [c for c in candidates if c.get("asset_type") == "export" and c.get("path", "").endswith(".mp4")]
    latest_export = max(exports, key=lambda c: str(c.get("created_utc") or ""), default={})
    generation = bible.get("generation_policy", {})
    profile = generation.get("generation_profile", "balanced")
    pending_shots = sum(job.kind == "external:shot_bundle" and job.state != "succeeded" for job in current_jobs)
    minute_range = [pending_shots * 6, pending_shots * 10] if profile != "quality" else [pending_shots * 18, pending_shots * 26]
    stale = bool(frames and frames.get("plan_sha256") != plan_digest(project))
    frame_ready = bool(clips) and set(frames.get("prepared_frames", {})) == {str(s["shot_number"]) for s in clips}
    from mythoframe.manual_images import manual_image_packet
    from mythoframe.image_tools import image_tool_snapshot
    from mythoframe.voice_tools import snapshot as voice_snapshot
    manual_packet = manual_image_packet(project)
    if manual_packet["enabled"]:
        frame_ready = manual_packet["complete"]
    return {"slug": slug, "revision": project_revision(project), "brief": brief,
            "capabilities": {"reuse_proof_jobs": True},
            "title": bible.get("project", {}).get("title", slug), "source": bible.get("source", {}),
            "story_arc": bible.get("story_arc", {}), "generation": generation,
            "script": (project / "script.md").read_text(encoding="utf-8-sig") if (project / "script.md").is_file() else "",
            "characters": read_json(project / "characters.json").get("characters", []),
            "shots": clips, "frames": {**frames, "stale": stale, "complete": frame_ready}, "latest_export": latest_export,
            "manual_images": manual_packet,
            "image_tools": image_tool_snapshot(root, project),
            "voice_tools": voice_snapshot(root, project),
            "exports": exports, "run": run, "remaining_minutes": minute_range,
            "jobs": [{"id": j.id, "kind": j.kind, "state": j.state, "shot": j.shot_number,
                      "message": j.output.get("message", ""), "progress": j.output.get("progress", 0),
                      "error": j.error, "created_utc": j.created_utc, "updated_utc": j.updated_utc} for j in current_jobs],
            "deliverables": [name for name in ("script.md", "adaptation.md", "shot_table.csv", "characters.json", "worlds.json", "voice_lines.csv", "sound_plan.csv", "video_prompts.csv") if (project / name).is_file()]}


def assert_no_active_run(root: Path, slug: str, *, ignore_storyboards: bool = False) -> None:
    active = [j for j in JobStore(root).list_jobs(project_slug=slug, states=("queued", "running", "waiting_external", "collecting", "waiting_for_user"))
              if not (ignore_storyboards and j.kind == "local:storyboard_preflight")]
    if active:
        raise ValueError("This episode already has an active run. Stop or finish it before starting another.")


def revise_episode(root: Path, slug: str, feedback: str) -> dict[str, Any]:
    assert_no_active_run(root, slug)
    if not 5 <= len(feedback.strip()) <= 6000:
        raise ValueError("Describe the change in 5–6000 characters.")
    store = JobStore(root)
    previous = next((j for j in store.list_jobs(project_slug=slug, limit=1000) if j.kind == "local:plan_and_queue"), None)
    project = project_dir(root, slug)
    if previous is None:
        # A reviewed plan can be authored directly by the main agent without a
        # second Codex planning job. It still has the same source intake record.
        previous_input = read_json(project / "episode_brief.json")
        if not str(previous_input.get("source_text") or "").strip() or previous_input.get("planner_provider") not in {"codex_director", "local_ollama", "local_bonsai"}:
            raise ValueError("This older project has no saved source brief. Create an episode with its actual source text first.")
        provider = previous_input["planner_provider"]
    else:
        previous_input, provider = previous.input, previous.provider
    payload = {**previous_input, "director_feedback": feedback.strip(), "production_mode": "storyboards",
               "auto_queue_video": False, "base_plan_sha256": plan_digest(project),
               "image_mode": read_json(project / "episode_brief.json").get("image_mode", previous_input.get("image_mode", "local_flux")),
               "previous_script": (project / "script.md").read_text(encoding="utf-8-sig")}
    from mythoframe.codex_director import CODEX_DIRECTOR_MODEL, CODEX_DIRECTOR_EFFORT
    from mythoframe.local_runtime import OLLAMA_MODEL
    from mythoframe.bonsai_director import BONSAI_MODEL
    config = {"model": CODEX_DIRECTOR_MODEL, "reasoning_effort": CODEX_DIRECTOR_EFFORT, "reserve_fallback": "gpt-reserve"} if provider == "codex_director" else {"model": BONSAI_MODEL if provider == "local_bonsai" else OLLAMA_MODEL}
    if provider == "codex_director":
        payload["director_config"] = config
    job = store.create_job(project_slug=slug, kind="local:plan_and_queue", provider=provider,
                          input=payload, idempotency_key=f"revise:{slug}:{uuid.uuid4().hex}",
                          requires_approval=False, estimated_cost="Codex subscription" if provider == "codex_director" else "0 LOCAL",
                          max_concurrency=1, candidate_limit=1, model=config["model"], settings=config)
    save_json(project / "production" / "run.json", {"job_ids": [job.id], "phase": "directing"})
    return {"job_id": job.id}


def resume_episode(root: Path, slug: str) -> dict[str, Any]:
    """Resume a stopped studio run, preserving all successful source jobs."""
    project = project_dir(root, slug)
    assert_no_active_run(root, slug)
    run = read_json(project / "production" / "run.json")
    store = JobStore(root)
    jobs = [store.get_job(i) for i in run.get("job_ids", [])]
    if not jobs:
        raise ValueError("No saved episode run to resume.")
    if run.get("phase") in {"animation", "proof"} and run.get("plan_sha256") != plan_digest(project):
        raise ValueError("The creative plan changed. Prepare new storyboards before a new animation run.")
    # Validate the complete run before publishing any replacement work.
    for job in jobs:
        if job.provider not in {"local_minimax_h3", "local_ffmpeg", "local_ollama", "local_bonsai", "codex_director", "local"} or job.requires_approval:
            raise ValueError("Only this studio's unpaid local/subscription runs can be resumed here.")
        if job.state == "cancelled" and job.remote_id and job.output.get("provider_cancel_status") != "confirmed":
            raise ValueError("The previous model prompt has not confirmed cancellation. Wait or check Advanced before resuming.")
        if job.output.get("provider_cancel_status") in {"pending", "failed", "unresolved"}:
            raise ValueError("The previous model prompt has not confirmed cancellation. Wait or check Advanced before resuming.")
    mapping: dict[str, str] = dict(run.get("replacement_map", {}))
    def rebind(value):
        if isinstance(value, dict):
            return {k: rebind(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebind(v) for v in value]
        if isinstance(value, str):
            seen = set()
            while value in mapping and mapping[value] != value:
                if value in seen:
                    raise ValueError("Invalid cyclic recovery mapping.")
                seen.add(value)
                value = mapping[value]
        return value
    for job in jobs:
        if job.provider not in {"local_minimax_h3", "local_ffmpeg", "local_ollama", "local_bonsai", "codex_director", "local"} or job.requires_approval:
            raise ValueError("Only this studio's unpaid local/subscription runs can be resumed here.")
        if job.state == "succeeded":
            mapping[job.id] = job.id
            continue
        if job.output.get("provider_cancel_status") in {"pending", "failed"}:
            raise ValueError("The previous model prompt has not confirmed cancellation. Wait or check Advanced before resuming.")
        payload = rebind(job.input)
        if job.kind in {"local:storyboard_preflight", "local:plan_and_queue"} or (job.state != "cancelled" and payload == job.input):
            resumed = store.retry_job(job.id)
        else:
            resumed = store.create_job(project_slug=slug, kind=job.kind, provider=job.provider, input=payload,
                idempotency_key=f"{job.idempotency_key}:resume:{uuid.uuid4().hex}",
                estimated_cost=job.estimated_cost, estimated_cost_amount=job.estimated_cost_amount, cost_currency=job.cost_currency,
                stage=job.stage, shot_number=job.shot_number, model=job.model, settings=job.settings,
                max_concurrency=job.max_concurrency, candidate_limit=job.candidate_limit)
        mapping[job.id] = resumed.id
        # Persist each successfully created replacement while still holding the
        # route's project lock. A later error leaves it visible to Stop/Resume.
        partial = rebind(run)
        partial["previous_job_ids"] = run["job_ids"]
        partial["replacement_map"] = {old: rebind(new) for old, new in mapping.items()}
        save_json(project / "production" / "run.json", partial)
    updated = rebind(run)
    updated["previous_job_ids"] = run["job_ids"]
    updated["replacement_map"] = {old: rebind(new) for old, new in mapping.items()}
    save_json(project / "production" / "run.json", updated)
    return {"job_ids": updated["job_ids"]}


def create_episode(root: Path, data: dict[str, Any]) -> dict[str, Any]:
    from mythoframe.local_studio import create_local_production
    text = str(data.get("source_text") or "").strip()
    book = str(data.get("book_title") or "").strip()
    if data.get("planner_provider") in {"local_ollama", "local_bonsai"} and data.get("production_mode") == "automatic":
        raise ValueError("Offline directing requires manual storyboard review. Choose storyboard preparation or plan-only mode.")
    if data.get("planner_provider") == "local_ollama":
        from mythoframe.local_runtime import local_runtime_status
        if not local_runtime_status(root)["offline_planning_ready"]:
            raise ValueError("旧版离线编剧 Qwen3-VL 8B 未安装或不可用。请在导演选项中选择 Codex Luna；不会自动下载模型或改用云端。")
    if len(text) < 80:
        raise ValueError("Paste the actual scene/chapter text (at least 80 characters). A book title alone cannot establish the plot.")
    if data.get("planner_provider") == "local_bonsai":
        from mythoframe.bonsai_director import require_bonsai_ready
        require_bonsai_ready(root)
    if str(data.get("planner_provider") or "codex_director") == "codex_director":
        from mythoframe.codex_director import require_codex_ready
        require_codex_ready()
    result = create_local_production(root, title=str(data.get("title") or book or "新短剧"),
        slug=str(data.get("slug") or ""), source_text=text,
        target_seconds=data.get("target_seconds", 20), aspect_ratio=str(data.get("aspect_ratio") or "9:16"),
        visual_style=str(data.get("visual_style") or "cinematic Chinese fantasy animation, dramatic motivated lighting"),
        language="zh-CN", rights_basis=str(data.get("rights_basis") or "private_study"),
        generation_profile=str(data.get("generation_profile") or "balanced"), auto_queue_video=False,
        planner_provider=str(data.get("planner_provider") or "codex_director"),
        book_title=book, book_author=str(data.get("book_author") or ""), chapters=str(data.get("chapters") or ""),
        production_mode=str(data.get("production_mode") or "storyboards"),
        image_mode=str(data.get("image_mode") or "local_flux"),
        deflicker=data.get("finishing_filter") == "deflicker",
        speech_mode=str(data.get("speech_mode") or "native"),
        source_images=data.get("source_images") or [],
        initial_brief={k: v for k, v in data.items() if k not in {"source_images", "expected_revision"}})
    return {"slug": result["project_slug"], "job_id": result["job"].id}


def retry_planning_with(root: Path, slug: str, provider: str) -> dict[str, Any]:
    """Explicit recovery only, preserving original failures and source material."""
    from mythoframe.bonsai_director import require_bonsai_ready, BONSAI_MODEL
    from mythoframe.codex_director import require_codex_ready, CODEX_DIRECTOR_MODEL, CODEX_DIRECTOR_EFFORT
    if provider not in {"local_bonsai", "codex_director"}:
        raise ValueError("请选择 Bonsai 或 GPT-6 Luna。")
    assert_no_active_run(root, slug)
    project = project_dir(root, slug)
    if rows(project / "shot_table.csv"):
        raise ValueError("已有分镜，请使用修改意见修订，不要重建已有计划。")
    store = JobStore(root)
    previous = next((j for j in store.list_jobs(project_slug=slug, limit=1000) if j.kind == "local:plan_and_queue"), None)
    if previous is None or previous.state not in {"failed", "interrupted", "cancelled"}:
        raise ValueError("没有可恢复的失败剧本任务。")
    if provider == "local_bonsai":
        require_bonsai_ready(root)
    else:
        require_codex_ready()
    model = BONSAI_MODEL if provider == "local_bonsai" else CODEX_DIRECTOR_MODEL
    config = {"model": model, "reasoning_effort": None if provider == "local_bonsai" else CODEX_DIRECTOR_EFFORT}
    payload = {**previous.input, "planner_provider": provider, "director_config": config,
               "auto_queue_video": False, "production_mode": "storyboards",
               "director_attempt": uuid.uuid4().hex}
    if previous.input.get("production_mode") == "plan":
        payload["production_mode"] = "plan"
    job = store.create_job(project_slug=slug, kind="local:plan_and_queue", provider=provider,
        input=payload, idempotency_key=f"recover-director:{slug}:{payload['director_attempt']}",
        model=model, settings=config, max_concurrency=1, candidate_limit=1,
        estimated_cost="0 LOCAL" if provider == "local_bonsai" else "Codex subscription")
    brief = read_json(project / "episode_brief.json")
    save_json(project / "episode_brief.json", {**brief, "planner_provider": provider, "director_config": config})
    save_json(project / "production" / "run.json", {"job_ids": [job.id], "phase": "directing", "previous_job_ids": [previous.id]})
    return {"job_id": job.id, "provider": provider, "model": model}


def enqueue_storyboards(root: Path, slug: str, *, automatic: bool = False) -> Job:
    project = project_dir(root, slug)
    if read_json(project / "episode_brief.json").get("image_mode") == "manual_gpt":
        raise ValueError("当前使用网页出图模式，请上传图片；不会自动调用 FLUX 替换你的素材。")
    fingerprint = plan_digest(project)
    if not rows(project / "shot_table.csv"):
        raise ValueError("Finish the episode script first.")
    store = JobStore(root)
    job = store.create_job(project_slug=slug, kind="local:storyboard_preflight", provider="local_minimax_h3",
        input={"plan_sha256": fingerprint, "automatic": automatic},
        idempotency_key=f"storyboards:{slug}:{fingerprint}:{automatic}",
        max_concurrency=1, candidate_limit=1, requires_approval=False, estimated_cost="0 LOCAL")
    if job.state in {"cancelled", "interrupted", "failed"}:
        job = store.retry_job(job.id)
    save_json(project / "production" / "run.json", {"job_ids": [job.id], "phase": "storyboards"})
    return job


def _output_graph(nodes: dict[str, Any]) -> dict[str, Any]:
    required: set[str] = set()
    def visit(identifier: str) -> None:
        if identifier in required:
            return
        required.add(identifier)
        for value in nodes[identifier]["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and str(value[0]) in nodes:
                visit(str(value[0]))
    for identifier, node in nodes.items():
        if node["class_type"] == "SaveImage":
            visit(identifier)
    return {key: nodes[key] for key in sorted(required)}


def run_storyboards(root: Path, project: Path, job: Job, *, cancelled=None) -> dict[str, Any]:
    from mythoframe.comfy_h3 import ComfyH3Provider, flux_consistent_first_frame_nodes, _json_request, _history, _output_descriptor, _reference_dimensions, _queue_position
    from mythoframe.local_runtime import require_flux_models, ensure_comfy_running
    from mythoframe.local_studio import _identity_prompt, _storyboard_prompt, _world_reference_prompt, _stable_plan_seed
    from mythoframe.release_readiness import local_generation_permitted
    if not local_generation_permitted(project):
        raise PermissionError("Choose a source-use basis in the episode brief first.")
    if plan_digest(project) != job.input["plan_sha256"]:
        raise ValueError("Script changed; prepare storyboards from the current script.")
    if read_json(project / "episode_brief.json").get("image_mode") == "manual_gpt":
        raise ValueError("This episode now uses manual image uploads; the old FLUX job cannot replace them.")
    require_flux_models(root)
    ensure_comfy_running(root)
    provider = ComfyH3Provider(root)
    store = JobStore(root)
    def is_cancelled():
        current = store.get_job(job.id)
        return (cancelled is not None and cancelled()) or current.state != "running" or current.attempt_count != job.attempt_count
    cache = project / "inputs" / "studio-frames" / job.id
    cache.mkdir(parents=True, exist_ok=True)
    continuity = read_json(project / "continuity_plan.json")
    by_shot = {int(r["shot_number"]): r for r in continuity["shots"]}
    boundaries = {r["boundary_id"]: r for r in continuity["boundaries"]}
    characters = read_json(project / "characters.json")["characters"]
    by_character = {r["id"]: r for r in characters}
    worlds = read_json(project / "worlds.json")
    bible = read_json(project / "project_bible.json")
    dimensions = bible["generation_policy"]["generation_dimensions"]
    width, height = _reference_dimensions(*dimensions)
    identity = _identity_prompt(characters)
    identity_seed = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big")
    from mythoframe.comfy_h3 import _prepared_frame_source
    declared_images = bible.get("source", {}).get("source_images", [])
    identity_image_name = ""
    if declared_images:
        source = _prepared_frame_source(root, project.name, declared_images[0])
        source_hash = declared_images[0]["sha256"]
        identity_image_name = provider._upload_image(source, f"studio-cast:{source_hash}", expected_sha256=source_hash)
    manifest: dict[str, Any] = {"job_id": job.id, "plan_sha256": job.input["plan_sha256"], "prepared_frames": {}, "review": {}, "approved": False}
    for shot in rows(project / "shot_table.csv"):
        number = int(shot["shot_number"])
        if is_cancelled():
            raise RuntimeError("Storyboard preparation cancelled.")
        manifest["preparing_shot"] = number
        manifest["total_shots"] = len(by_shot)
        save_json(project / "production" / "frames.json", manifest)
        row = by_shot[number]
        previous = by_shot.get(number - 1, {})
        shared_entry = (manifest["prepared_frames"].get(str(number - 1), {}).get("exit")
                        if previous.get("continuity_mode") in {"match_action", "environment_reveal"} else None)
        entry, last = boundaries[row["entry_boundary_id"]], boundaries[row["exit_boundary_id"]]
        terminal = row.get("continuity_mode") == "scene_change"
        last_prompt = row.get("terminal_frame_prompt", "") if terminal else last["frame_prompt"]
        if row.get("use_exit_keyframe") and not last_prompt:
            raise ValueError(f"Shot {number} needs a final composition in its own scene.")
        world = _world_reference_prompt(worlds, row["scene_id"], row.get("prop_ids", []))
        nodes = flux_consistent_first_frame_nodes(identity_prompt=identity,
            storyboard_prompt=_storyboard_prompt({**shot, "image_prompt": entry["frame_prompt"]}, entry["character_ids"], by_character),
            last_frame_prompt=_storyboard_prompt({**shot, "image_prompt": last_prompt}, entry["character_ids"] if terminal else last["character_ids"], by_character) if row.get("use_exit_keyframe") else "",
            world_prompt=world, width=width, height=height, identity_seed=identity_seed,
            shot_seed=_stable_plan_seed(project.name, entry),
            last_frame_seed=_stable_plan_seed(project.name, {"shot": number, "side": "scene-terminal", "frame_prompt": last_prompt} if terminal else last),
            world_seed=_stable_plan_seed(project.name, {"world_prompt": world}),
            filename_prefix=f"mythoframe/{project.name}/preflight/{job.id}/{number}/attempt-{job.attempt_count}",
            save_character_reference=number == 1, use_identity_reference=bool(entry["character_ids"]), identity_image_name=identity_image_name)
        if shared_entry:
            nodes.pop("291", None)
        workflow = _output_graph(nodes)
        record_path = cache / f"shot-{number:03d}.json"
        record = read_json(record_path)
        cached_frames = record.get("frames", {})
        expected_roles = {"entry", "exit"} if row.get("use_exit_keyframe") else {"entry"}
        if number == 1:
            expected_roles.add("cast")
        if set(cached_frames) == expected_roles:
            for frame in cached_frames.values():
                _prepared_frame_source(root, project.name, frame)
            if shared_entry:
                cached_frames["entry"] = shared_entry
            manifest["prepared_frames"][str(number)] = cached_frames
            save_json(project / "production" / "frames.json", manifest)
            continue
        if record and (not record.get("remote_id") or not _history(str(record["remote_id"]))):
            found = provider._find_remote_for_workflow(record["workflow"])
            if found:
                record["remote_id"] = found
                save_json(record_path, record)
            elif job.attempt_count > int(record.get("attempt", 1)):
                # Complete queue/history were readable and proved absence.
                # Only an explicit resumed attempt may submit fresh work.
                save_json(cache / f"shot-{number:03d}-absent-attempt-{record.get('attempt', 1)}.json", record)
                record = {}
            else:
                raise RuntimeError("The saved storyboard prompt is absent from ComfyUI. Retry this local task explicitly to recreate only its unfinished frames.")
        if record.get("remote_id"):
            previous_history = _history(record["remote_id"])
            if previous_history.get("status", {}).get("status_str") == "error":
                position, running = _queue_position(_json_request("GET", "/queue", timeout=10), record["remote_id"])
                if running or position is not None:
                    raise RuntimeError("The previous storyboard prompt is still stopping. Wait before retrying.")
                save_json(cache / f"shot-{number:03d}-failed-{record['remote_id']}.json", record)
                record = {}
        if not workflow:
            history = {"status": {"completed": True}, "outputs": {}}
        if not record and workflow:
            provider._preflight_node_types(workflow)
            save_json(record_path, {"workflow": workflow, "submission_started": True, "attempt": job.attempt_count})
            response = _json_request("POST", "/prompt", {"prompt": workflow}, timeout=60)
            remote = str(response.get("prompt_id") or "")
            if not remote or response.get("node_errors"):
                raise RuntimeError(f"Storyboard {number} workflow was not fully accepted.")
            record = {"workflow": workflow, "remote_id": remote, "attempt": job.attempt_count}
            save_json(record_path, record)
        remote = str(record.get("remote_id") or "")
        if not remote and workflow:
            remote = provider._find_remote_for_workflow(record["workflow"])
            if not remote:
                raise RuntimeError("Storyboard submission needs reconciliation; a duplicate was not submitted.")
            record["remote_id"] = remote
            save_json(record_path, record)
        deadline = time.monotonic() + 1200
        while workflow:
            if is_cancelled():
                # Cancel only this tracked prompt; leave other projects alone.
                _json_request("POST", "/queue", {"delete": [remote]}, timeout=10)
                _, running = _queue_position(_json_request("GET", "/queue", timeout=10), remote)
                if running:
                    _json_request("POST", "/interrupt", {"prompt_id": remote}, timeout=10)
                raise RuntimeError("Storyboard preparation cancelled.")
            history = _history(remote)
            status = history.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"Storyboard {number} failed in ComfyUI; see its saved workflow.")
            if status.get("completed"):
                break
            if time.monotonic() > deadline:
                _json_request("POST", "/queue", {"delete": [remote]}, timeout=10)
                _, running = _queue_position(_json_request("GET", "/queue", timeout=10), remote)
                if running:
                    _json_request("POST", "/interrupt", {"prompt_id": remote}, timeout=10)
                raise TimeoutError(f"Storyboard {number} exceeded 20 minutes; its prompt is saved for recovery.")
            time.sleep(2)
        frame_set = {"entry": shared_entry} if shared_entry else {}
        for role, node_id in (("entry", "291"), ("exit", "292"), ("cast", "290")):
            if node_id not in workflow:
                continue
            descriptor = _output_descriptor(history, node_id, {".png"})
            if not descriptor:
                raise RuntimeError(f"Storyboard {number} is missing its {role} image.")
            source = provider._download_output(remote, descriptor)
            destination = cache / f"shot-{number:03d}-{role}.png"
            atomic_copy_file(source, destination)
            frame_set[role] = {"path": destination.relative_to(project).as_posix(), "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}
        manifest["prepared_frames"][str(number)] = frame_set
        record["frames"] = frame_set
        record["attempt"] = job.attempt_count
        save_json(record_path, record)
        save_json(project / "production" / "frames.json", manifest)
    if plan_digest(project) != job.input["plan_sha256"]:
        raise ValueError("Script changed during preparation. Frames are retained but must be regenerated for the new script.")
    manifest["preparing_shot"] = None
    save_json(project / "production" / "frames.json", manifest)
    if job.input.get("automatic"):
        # Old Astra-authored plans remain reviewable without rewriting history;
        # all new review invocations use the configured Luna director.
        from mythoframe.codex_director import CODEX_DIRECTOR_MODEL
        if bible.get("generation_policy", {}).get("planning_model") not in {"gpt-6-astra", "gpt-5.6-luna", CODEX_DIRECTOR_MODEL}:
            return {"message": "Offline storyboards ready. Manual review is required; no cloud review was called."}
        if is_cancelled():
            raise RuntimeError("Storyboard review cancelled.")
        from mythoframe.codex_director import direct_json
        images = [project / frame["path"] for frames in manifest["prepared_frames"].values() for frame in frames.values()]
        schema = {"type": "object", "properties": {"acceptable": {"type": "boolean"}, "notes": {"type": "string"},
                  "defects": {"type": "array", "items": {"type": "string"}}}}
        review = direct_json("Review these cast/storyboard images in supplied order against this plan. "
            "Reject changes in face/costume/props, unsupported feet/hands, confused staging or mismatched scene geometry. "
            "Check that actions are understandable. Approve only if ready for video generation. This is image preflight, "
            "not human approval of final video or sound.\n" + json.dumps({"shots": rows(project / "shot_table.csv"), "continuity": continuity}, ensure_ascii=False),
            schema, images=images, cancelled=is_cancelled, evidence=cache / "director-review")
        with project_lock(project):
            if is_cancelled():
                raise RuntimeError("Storyboard review cancelled; animation was not queued.")
            manifest["review"] = review
            manifest["approved"] = review.get("acceptable") is True
            save_json(project / "production" / "frames.json", manifest)
            if manifest["approved"]:
                result = generate_episode(root, project.name, project_revision(project), reviewed=True, from_preflight=True)
                return {"message": "Storyboards passed director review; animation queued.", **result}
    return {"message": "Storyboards ready for review." if not manifest["review"] else "Director found storyboard issues; review before animation.", "frame_count": len(manifest["prepared_frames"])}


def generate_episode(root: Path, slug: str, expected_revision: str, *, reviewed: bool, from_preflight: bool = False) -> dict[str, Any]:
    from mythoframe.local_studio import enqueue_local_h3_shot_bundles, enqueue_local_h3_upscales, enqueue_local_preview
    project = project_dir(root, slug)
    with project_lock(project):
        assert_project_revision(project, expected_revision)
        assert_no_active_run(root, slug, ignore_storyboards=from_preflight)
        frames = read_json(project / "production" / "frames.json")
        if not frames or frames.get("plan_sha256") != plan_digest(project):
            raise ValueError("Prepare current storyboards before animating.")
        if not reviewed:
            raise ValueError("Review the storyboard sequence before animating.")
        if frames.get("image_mode") == "manual_gpt":
            from mythoframe.manual_images import manual_image_packet
            if not manual_image_packet(project)["complete"]:
                raise ValueError("请先补齐角色图和所有起止关键帧，再开始动画。")
        prepared = {int(k): v for k, v in frames["prepared_frames"].items()}
        if set(prepared) != {int(s["shot_number"]) for s in rows(project / "shot_table.csv")}:
            raise ValueError("Complete every canonical shot's keyframes before continuing the whole episode.")
        from mythoframe.comfy_h3 import _prepared_frame_source
        for roles in prepared.values():
            for value in roles.values():
                _prepared_frame_source(root, slug, value)
        run = read_json(project / "production" / "run.json")
        reused = []
        if run.get("phase") == "proof":
            from mythoframe.speech_pipeline import load_policy, policy_digest
            current_audio_policy = load_policy(project)
            if run.get("plan_sha256") != plan_digest(project):
                raise ValueError("The proof belongs to a different plan; review it before reusing footage.")
            store = JobStore(root)
            reused = [store.get_job(i) for i in run.get("source_job_ids", [])]
            candidates = load_asset_manifest(project).get("candidates", [])
            seen = set()
            for job in reused:
                frozen_policy = job.input.get("audio_policy_sha256")
                if frozen_policy and frozen_policy != policy_digest(current_audio_policy):
                    raise ValueError("声线设置改变，不能复用旧声音的测试镜头。请先重新做动作测试。")
                if not frozen_policy and current_audio_policy["mode"] != "native":
                    raise ValueError("旧测试镜头没有固定声线；请先以新配音方式重做测试。")
                if (job.project_slug != slug or job.kind != "external:shot_bundle" or job.provider != "local_minimax_h3"
                    or job.state != "succeeded" or job.shot_number not in prepared or job.shot_number in seen):
                    raise ValueError("Every proof must be a unique successful local H3 shot before continuing.")
                if job.input.get("prepared_frames") != prepared[job.shot_number]:
                    raise ValueError("Proof frames differ from the current frozen inputs; review before reusing.")
                clips = [c for c in candidates if c.get("asset_type") == "video_clip"
                         and c.get("provenance", {}).get("job_id") == job.id and c.get("status") != "rejected"]
                if len(clips) != 1:
                    raise ValueError("A successful proof needs exactly one non-rejected collected clip before reuse.")
                clip_path = (project / str(clips[0].get("path") or "")).resolve()
                if not clip_path.is_relative_to(project.resolve()) or not clip_path.is_file():
                    raise ValueError("The reusable proof clip is missing or outside this project.")
                expected_hash = clips[0].get("provenance", {}).get("settings", {}).get("collected_sha256")
                if not expected_hash or hashlib.sha256(clip_path.read_bytes()).hexdigest() != expected_hash:
                    raise ValueError("The reusable proof clip changed after collection; review before continuing.")
                seen.add(job.shot_number)
            if not reused:
                raise ValueError("The proof checkpoint has no source jobs to preserve.")
        remaining = sorted(set(prepared) - {j.shot_number for j in reused})
        raw = reused + (enqueue_local_h3_shot_bundles(root, slug, prepared_frames_by_shot=prepared,
                          shot_numbers=remaining if reused else None) if remaining else [])
        raw.sort(key=lambda j: int(j.shot_number or 0))
        enhanced = enqueue_local_h3_upscales(root, slug, raw)
        preview = enqueue_local_preview(root, slug, raw, delivery_jobs=enhanced)
        voice_ids = list(dict.fromkeys(j.input["fixed_voice_job_id"] for j in raw if j.input.get("fixed_voice_job_id")))
        ids = voice_ids + [j.id for j in raw + enhanced + [preview]]
        frames["approved"] = True
        save_json(project / "production" / "frames.json", frames)
        save_json(project / "production" / "run.json", {"job_ids": ids, "phase": "animation", "plan_sha256": plan_digest(project), "source_job_ids": [j.id for j in raw], "preview_job_id": preview.id})
        return {"job_ids": ids, "preview_job_id": preview.id}
