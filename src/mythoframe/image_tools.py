"""Local still-image tools with durable jobs and explicit candidate adoption.

These are not hidden replacements for uploaded images or an identity guarantee.
SDXL drafts/style transfer and FIBO edits share the managed Comfy GPU queue.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path
import time
import uuid
from typing import Any

from mythoframe.jobs import Job, JobStore
from mythoframe.local_runtime import COMFY_IMAGE_TOOL_PROFILES, confined_workspace_path, comfy_profile
from mythoframe.media import inspect_media_file
from mythoframe.project import project_dir
from mythoframe.storage import atomic_copy_file, atomic_write_text, project_lock

SDXL = "animagine-xl-4.0-opt.safetensors"
FIBO = "fibo2_edit_turbo_int8_convrot.safetensors"
BIREFNET = "birefnet_v2_lite_dis5k_bf16.safetensors"
MODEL_INFO = {
    SDXL: ("checkpoints", 6938350040, "6327eca98bfb6538dd7a4edce22484a1bbc57a8cff6b11d075d40da1afb847ac"),
    FIBO: ("diffusion_models", 8408562474, "1f6fa7c499191f405467123f655f11762661eaa5bd479d1da8f161398ef72c3b"),
    BIREFNET: ("background_removal", 70840762, "a48ac78f2032585406560961102e9a217d424c80649ebc737a42d5c09dbc212a"),
}
MODELS = {"sdxl_draft": SDXL, "sdxl_style": SDXL, "fibo_edit": FIBO, "birefnet_mask": BIREFNET}
READY_KEYS = {SDXL: "sdxl_ready", FIBO: "fibo_ready", BIREFNET: "birefnet_ready"}
MODES = MODELS.keys()
KIND = "local:image_tool"
_VERIFIED: set[tuple] = set()
SDXL_NEGATIVE = "lowres, worst quality, bad quality, bad anatomy, extra fingers, extra limbs, extra people, text, watermark"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _save(path: Path, value: dict) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _record_image_run(root: Path, slug: str, job_id: str, operation: str) -> None:
    run_path=confined_workspace_path(root,"projects",slug,"production","run.json")
    previous=_read(run_path)
    current={"job_ids":[job_id],"phase":"image_tools","operation":operation}
    if previous==current:
        return
    if previous:
        history=confined_workspace_path(root,"projects",slug,"production","run-history",
            f"image-tool-{job_id}-{uuid.uuid4().hex}.json")
        _save(history,previous)
    _save(run_path,current)


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def model_path(root: Path, name: str) -> Path:
    kind, _, _ = MODEL_INFO[name]
    store = "platform-upgrade-20261210" if name == BIREFNET else "community-upgrade-20261107"
    return confined_workspace_path(root, ".tools", store, "models", kind, name)


def tool_status(root: Path) -> dict:
    profile = comfy_profile(root)
    modern = profile in COMFY_IMAGE_TOOL_PROFILES
    def present(name):
        path = model_path(root, name)
        return path.is_file() and not path.with_name(path.name + ".aria2").exists() and path.stat().st_size == MODEL_INFO[name][1]
    return {"sdxl_ready": present(SDXL) and modern, "fibo_ready": present(FIBO) and modern,
            "birefnet_ready": profile == "comfy048_local" and present(BIREFNET),
            "runtime_ready": modern, "experimental": True,
            "message": "本机图像工具；结果先保存为候选，不会覆盖现有分镜。"}


def require_model(root: Path, name: str) -> None:
    path = model_path(root, name)
    if not path.is_file():
        raise ValueError("本机图像工具尚未安装，不能开始生成。")
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, MODEL_INFO[name][2])
    if key not in _VERIFIED:
        if stat.st_size != MODEL_INFO[name][1] or digest(path) != MODEL_INFO[name][2]:
            raise ValueError("图像模型校验失败，请检查安装；不会自动下载替代模型。")
        _VERIFIED.add(key)


def image_size(width: int, height: int, multiple: int = 16) -> tuple[int, int]:
    if type(width) is not int or type(height) is not int or not 256 <= min(width, height) or max(width, height) > 8192:
        raise ValueError("图片尺寸须在 256–8192 像素范围内。")
    if max(width, height) / min(width, height) > 8:
        raise ValueError("画幅过长，请使用接近常见横屏／竖屏的图片。")
    scale = min(1.0, math.sqrt(1024**2 / (width * height)))
    w, h = max(multiple, round(width * scale / multiple) * multiple), max(multiple, round(height * scale / multiple) * multiple)
    if min(w, h) < 128:
        raise ValueError("画幅过长，请使用接近常见横屏／竖屏的图片。")
    return w, h


def sdxl_graph(prompt: str, *, width: int, height: int, seed: int, prefix: str,
               image: str = "", denoise: float = 0.3) -> dict:
    if not 0.1 <= denoise <= 0.6:
        raise ValueError("风格化强度须在 0.1–0.6 之间。")
    w, h = image_size(width, height, 64)
    nodes = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": SDXL}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["1", 1], "text": prompt + ", masterpiece, high score, great score, absurdres"}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["1", 1], "text": SDXL_NEGATIVE}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
        "5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
                "latent_image": ["4", 0], "seed": seed, "steps": 28, "cfg": 7.0,
                "sampler_name": "euler_ancestral", "scheduler": "normal", "denoise": denoise if image else 1.0}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": prefix}},
    }
    if image:
        nodes["10"] = {"class_type": "LoadImage", "inputs": {"image": image}}
        nodes["11"] = {"class_type": "ImageScale", "inputs": {"image": ["10", 0], "width": w, "height": h, "upscale_method": "lanczos", "crop": "disabled"}}
        nodes["4"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["11", 0], "vae": ["1", 2]}}
    return nodes


def fibo_graph(prompt: str, *, image: str, width: int, height: int, seed: int,
               prefix: str, mask: str = "") -> dict:
    if not image:
        raise ValueError("FIBO Edit Turbo 必须提供原图，不能作为文生图模型。")
    w, h = image_size(width, height)
    nodes = {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {"class_type": "UNETLoader", "inputs": {"unet_name": FIBO, "weight_dtype": "default"}},
        "3": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_4b_int8_convrot.safetensors", "type": "fibo2", "device": "default"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors"}},
        "5": {"class_type": "TextEncodeFibo2", "inputs": {"clip": ["3", 0], "vae": ["4", 0],
                "prompt": prompt, "negative_prompt": "", "images.image_1": ["1", 0],
                "width": w, "height": h, "batch_size": 1}},
        "6": {"class_type": "KSampler", "inputs": {"model": ["2", 0], "positive": ["5", 0], "negative": ["5", 1],
                "latent_image": ["5", 2], "seed": seed, "steps": 4, "cfg": 1.0,
                "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["4", 0]}},
        "8": {"class_type": "ImageScale", "inputs": {"image": ["7", 0], "width": width, "height": height, "upscale_method": "lanczos", "crop": "disabled"}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": prefix}},
    }
    if mask:
        # Red-channel grayscale mask: white=replace, black=original. Do not use
        # LoadImage's inverted alpha mask. Composite at the ORIGINAL resolution.
        nodes["10"] = {"class_type": "LoadImageMask", "inputs": {"image": mask, "channel": "red"}}
        nodes["11"] = {"class_type": "ImageCompositeMasked", "inputs": {"destination": ["1", 0], "source": ["8", 0],
                        "mask": ["10", 0], "x": 0, "y": 0, "resize_source": False}}
        nodes["9"]["inputs"]["images"] = ["11", 0]
    return nodes


def birefnet_graph(*, image: str, prefix: str) -> dict:
    if not image:
        raise ValueError("提取前景遮罩需要原图。")
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image}},
        "2": {"class_type": "LoadBackgroundRemovalModel", "inputs": {"bg_removal_name": BIREFNET}},
        "3": {"class_type": "RemoveBackground", "inputs": {"bg_removal_model": ["2", 0], "image": ["1", 0], "resolution": 1024}},
        "4": {"class_type": "MaskToImage", "inputs": {"mask": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["4", 0], "filename_prefix": prefix}},
    }


def _stage(root: Path, project: Path, upload: dict, role: str) -> dict:
    from mythoframe.uploads import stage_upload
    if not isinstance(upload, dict):
        raise ValueError("请提供图片文件。")
    encoded = str(upload.get("data_base64") or "")
    if len(encoded) > 14 * 1024**2:
        raise ValueError("图片最大 10MB。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("图片数据损坏。") from exc
    if len(data) > 10 * 1024**2:
        raise ValueError("图片最大 10MB。")
    staged = stage_upload(root, asset_type="storyboard", filename=str(upload.get("name") or ""),
                          content_type=str(upload.get("content_type") or ""), declared_length=len(data), stream=BytesIO(data))
    try:
        facts = inspect_media_file(staged.path)
        w, h = int(facts.get("width") or 0), int(facts.get("height") or 0)
        image_size(w, h)
        sha = hashlib.sha256(data).hexdigest()
        path = confined_workspace_path(root, "projects", project.name, "inputs", "studio-frames", "image-tools", f"{role}-{sha}{staged.path.suffix}")
        atomic_copy_file(staged.path, path)
        return {"path": path.relative_to(project).as_posix(), "sha256": sha, "width": w, "height": h}
    finally:
        staged.path.unlink(missing_ok=True)


def enqueue_image_tool(root: Path, slug: str, body: dict) -> dict:
    from mythoframe.release_readiness import local_generation_permitted
    from mythoframe.studio import assert_no_active_run, plan_digest
    from mythoframe.storage import assert_project_revision
    project = project_dir(root, slug)
    mode = str(body.get("mode") or "")
    if mode not in MODES:
        raise ValueError("请选择一个本机图像工具。")
    prompt = str(body.get("prompt") or "").strip()
    if mode == "birefnet_mask":
        prompt = ""
    elif not prompt or len(prompt) > (2000 if mode.startswith("sdxl") else 10000):
        raise ValueError("请填写有效的绘图／修改指令。SDXL 建议使用简短英文标签。")
    if not tool_status(root)[READY_KEYS[MODELS[mode]]]:
        raise ValueError("所选本机图像工具尚未安装或启用。")
    with project_lock(project):
        assert_project_revision(project, str(body.get("expected_revision") or ""))
        assert_no_active_run(root, slug)
        if not local_generation_permitted(project):
            raise PermissionError("请先设置作品的素材使用范围。")
        require_model(root, MODELS[mode])
        source = _stage(root, project, body["image"], "source") if body.get("image") else None
        mask = _stage(root, project, body["mask"], "mask") if body.get("mask") else None
        if mode != "sdxl_draft" and not source:
            raise ValueError("所选模式需要一张原图。")
        if mode == "sdxl_draft" and source:
            raise ValueError("已有原图时请选择动漫风格化；不会悄悄忽略原图。")
        if mask and (mode != "fibo_edit" or not source or (source["width"], source["height"]) != (mask["width"], mask["height"])):
            raise ValueError("遮罩仅用于修图，且必须与原图尺寸完全一致。")
        try:
            seed = int(body.get("seed", 20261107))
            denoise = float(body.get("denoise", 0.3))
        except (TypeError, ValueError) as exc:
            raise ValueError("种子或风格化强度无效。") from exc
        if not 0 <= seed < 2**63 or not 0.1 <= denoise <= 0.6:
            raise ValueError("种子或风格化强度超出范围。")
        if mode == "birefnet_mask":
            seed, denoise = 0, 0.3
        payload = dict(mode=mode, prompt=prompt, image=source, mask=mask, seed=seed, denoise=denoise,
                       plan_sha256=plan_digest(project))
        key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        store = JobStore(root)
        job = store.create_job(project_slug=slug, kind=KIND, provider="local_minimax_h3", input=payload,
                               idempotency_key=f"image-tool:{slug}:{key}", max_concurrency=1, candidate_limit=1,
                               requires_approval=False, estimated_cost="0 LOCAL")
        if job.state in {"failed", "cancelled", "interrupted"}:
            job = store.retry_job(job.id)
        _record_image_run(root,slug,job.id,"image_tool")
        return {"job_id": job.id, "state": job.state, "message":
                "同参数候选已存在，没有重复生成。请查看下方结果。" if job.state == "succeeded"
                else "本机出图已排队。完成后先对比候选，原图不变。"}


def image_tool_snapshot(root: Path, project: Path) -> dict:
    jobs = [j for j in JobStore(root).list_jobs(project_slug=project.name) if j.kind == KIND][:12]
    return {"status": tool_status(root), "jobs": [{"id": j.id, "state": j.state, "mode": j.input.get("mode"),
            "prompt": j.input.get("prompt"), "source": j.input.get("image"), "output": j.output,
            "error": j.error} for j in jobs]}


def run_image_tool(root: Path, project: Path, job: Job, *, cancelled=None) -> dict:
    from mythoframe.comfy_h3 import ComfyH3Provider, _prepared_frame_source, _json_request, _history, _output_descriptor, _queue_position
    from mythoframe.local_runtime import ensure_comfy_running, require_shared_image_encoder_vae
    from mythoframe.studio import plan_digest
    from mythoframe.release_readiness import local_generation_permitted
    data = job.input
    if cancelled and cancelled():
        raise InterruptedError("出图已取消，未启动模型。")
    if data.get("mode") not in MODES or not local_generation_permitted(project):
        raise ValueError("图像任务配置或素材使用范围无效。")
    if plan_digest(project) != data["plan_sha256"]:
        raise ValueError("计划已经改变；请基于当前分镜创建新的修图任务。")
    mode = data["mode"]
    require_model(root, MODELS[mode])
    if mode == "birefnet_mask" and comfy_profile(root) != "comfy048_local":
        raise ValueError("所选工具需要 ComfyUI 0.48。")
    if data["mode"] == "fibo_edit":
        require_shared_image_encoder_vae(root)  # no unused FLUX diffusion-model dependency
    ensure_comfy_running(root)
    provider = ComfyH3Provider(root)
    uploads = {}
    for role in ("image", "mask"):
        if data.get(role):
            source = _prepared_frame_source(root, project.name, data[role])
            uploads[role] = provider._upload_image(source, f"image-tool:{job.id}:{role}", expected_sha256=data[role]["sha256"])
    w, h = (data["image"]["width"], data["image"]["height"]) if data.get("image") else (1024, 1024)
    prefix = f"mythoframe/{project.name}/image-tools/{job.id}/attempt-{job.attempt_count}"
    kwargs = dict(width=w, height=h, seed=data["seed"], prefix=prefix, image=uploads.get("image", ""))
    if mode == "birefnet_mask":
        graph = birefnet_graph(image=kwargs["image"], prefix=prefix)
    elif mode == "fibo_edit":
        graph = fibo_graph(data["prompt"], **kwargs, mask=uploads.get("mask", ""))
    else:
        graph = sdxl_graph(data["prompt"], **kwargs, denoise=data["denoise"])
    receipt = confined_workspace_path(root, "projects", project.name, "production", "image-tools", job.id + ".json")
    record = _read(receipt)
    if record:
        saved_graph = record.get("workflow", {})
        comparable = json.loads(json.dumps(saved_graph))
        if "9" in comparable:
            comparable["9"]["inputs"]["filename_prefix"] = prefix
        if comparable != graph:
            raise ValueError("已保存的修图流程与当前配置不一致；不会复用不匹配结果。")
        prior_remote = record.get("remote_id")
        prior_history = _history(prior_remote) if prior_remote else {}
        rejected = record.get("rejected") is True
        failed = prior_history.get("status", {}).get("status_str") == "error"
        if job.attempt_count > record.get("attempt", 1) and (rejected or failed):
            if prior_remote:
                position, running = _queue_position(_json_request("GET", "/queue", timeout=10), prior_remote)
                if running or position is not None:
                    raise RuntimeError("旧图像任务仍在停止，不能重复提交。")
            archive = receipt.with_name(f"{job.id}-attempt-{record.get('attempt', 1)}.json")
            if not archive.exists():
                _save(archive, record)
            record = {}
        else:
            # A lease/process interruption must follow the saved prompt rather
            # than sampling again with the new worker-attempt output prefix.
            graph = saved_graph
    remote = record.get("remote_id", "")
    if record and not remote:
        remote = provider._find_remote_for_workflow(graph)
        if not remote:
            raise RuntimeError("上次提交状态不确定，保留记录；请先检查，不能自动重复出图。")
    if remote and not _history(remote):
        raise RuntimeError("图像任务历史不可用；已保存请求编号，不会重复提交。")
    if not remote:
        if cancelled and cancelled():
            raise InterruptedError("出图已取消。")
        queue = _json_request("GET", "/queue", timeout=10)
        if queue.get("queue_running") or queue.get("queue_pending"):
            raise RuntimeError("另一个 Comfy 任务正在运行，请等待后重试；不会并行争用显存。")
        provider._preflight_node_types(graph)
        record = dict(workflow=graph, submission_started=True, attempt=job.attempt_count)
        _save(receipt, record)
        response = _json_request("POST", "/prompt", {"prompt": graph}, timeout=60)
        remote = response.get("prompt_id")
        if not remote or response.get("node_errors"):
            _save(receipt, {**record, "rejected": True, "node_errors": response.get("node_errors", {})})
            raise RuntimeError("图像流程没有被接受，详细信息已保存。")
    _save(receipt, {**record, "remote_id": remote})
    deadline = time.monotonic() + 1200
    while True:
        if (cancelled and cancelled()) or time.monotonic() > deadline:
            _json_request("POST", "/queue", {"delete": [remote]}, timeout=10)
            _, running = _queue_position(_json_request("GET", "/queue", timeout=10), remote)
            if running:
                _json_request("POST", "/interrupt", {"prompt_id": remote}, timeout=10)
            raise InterruptedError("图像任务停止；请求与已生成文件保留。")
        history = _history(remote)
        if history.get("status", {}).get("status_str") == "error":
            _save(receipt, {**record, "remote_id": remote, "error_history": history})
            raise RuntimeError("本机图像生成失败，流程和错误已保存，原图没有改变。")
        if history.get("status", {}).get("completed"):
            break
        time.sleep(2)
    descriptor = _output_descriptor(history, "9", {".png"})
    if not descriptor:
        raise RuntimeError("未收到真实图片输出。")
    path = confined_workspace_path(root, "projects", project.name, "inputs", "studio-frames", "image-tools", job.id + ".png")
    atomic_copy_file(provider._download_output(remote, descriptor), path)
    if cancelled and cancelled():
        raise InterruptedError("已停止，图片文件保留但未选入分镜。")
    message = ("前景遮罩已保存（白色为前景），可下载用于修图。" if mode == "birefnet_mask"
               else "候选图已保存。请对比原图，确认后再用于图片任务。")
    result = {"message": message, "image": {
        "path": path.relative_to(project).as_posix(), "sha256": digest(path)}, "mode": mode,
        "model": MODELS[mode], "seed": data["seed"],
        "masked_composite": bool(data.get("mask")), "approved": False}
    _save(receipt, {**record, "remote_id": remote, "result": result})
    return result


def adopt_image_tool(root: Path, slug: str, body: dict) -> dict:
    from mythoframe.comfy_h3 import _prepared_frame_source
    from mythoframe.manual_images import upload_manual_image
    from mythoframe.studio import plan_digest
    project = project_dir(root, slug)
    job = JobStore(root).get_job(str(body.get("job_id") or ""))
    if job.project_slug != slug or job.kind != KIND or job.state != "succeeded":
        raise ValueError("只能采用当前作品中已完成的真实图片。")
    if job.input.get("mode") == "birefnet_mask":
        raise ValueError("前景遮罩不能作为分镜原图；请下载用于修图。")
    if plan_digest(project) != job.input["plan_sha256"]:
        raise ValueError("原计划已改变，不能直接采用旧计划的修图。")
    image = job.output.get("image") or {}
    source = _prepared_frame_source(root, slug, image)
    if source.stat().st_size > 10 * 1024**2:
        raise ValueError("生成原图超过上传大小限制，请先导出较小原图。")
    with project_lock(project):
        result=upload_manual_image(root, slug, {**body, "image": {
            "name": source.name, "content_type": "image/png", "data_base64": base64.b64encode(source.read_bytes()).decode()}},
            provenance={"origin": "local_image_tool", "job_id": job.id, "model": job.output["model"],
                        "source_sha256": (job.input.get("image") or {}).get("sha256", ""), "mode": job.input["mode"]})
        _record_image_run(root,slug,job.id,"image_tool_adopted")
        return result
