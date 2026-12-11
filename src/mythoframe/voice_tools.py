"""Hash-bound fixed-speaker WAVs for auditions and opt-in new H3 AV takes.

Never redub old films in place or infer lip-sync quality from audio generation.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import time

from mythoframe.jobs import JobStore
from mythoframe.local_runtime import COMFY_RELAY_PROFILES, confined_workspace_path, comfy_profile, comfy_root
from mythoframe.storage import atomic_write_text, project_lock

KIND = "local:voice_tool"
MODEL = "Qwen3-TTS-12Hz-1.7B-CustomVoice"
VOICES = {"Uncle_Fu": "成熟低沉男声", "Dylan": "年轻男声（北京口音）", "Eric": "男声（四川口音）",
          "Vivian": "清亮女声", "Serena": "温柔女声"}


def status(root: Path) -> dict:
    model = confined_workspace_path(root, ".tools", "qwen3-voice", "model", "model.safetensors")
    tokenizer = confined_workspace_path(root, ".tools", "qwen3-voice", "model", "speech_tokenizer", "model.safetensors")
    code = confined_workspace_path(root, ".tools", "qwen3-voice", "packages", "qwen_tts", "__init__.py")
    return {"ready": comfy_profile(root) in COMFY_RELAY_PROFILES and model.is_file() and model.stat().st_size == 3833402552
            and tokenizer.is_file() and tokenizer.stat().st_size == 682293092 and code.is_file(),
            "model": MODEL, "voices": VOICES, "message": "固定声线试听；不会替换原片声音，也不自动修改口型。"}


def snapshot(root: Path, project: Path) -> dict:
    from mythoframe.studio import rows
    from mythoframe.speech_pipeline import load_policy, policy_digest
    jobs = [j for j in JobStore(root).list_jobs(project_slug=project.name) if j.kind == KIND][:10]
    settings_path = project / "production/voice-cast.json"
    cast = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    def progress(job):
        path = confined_workspace_path(root, "projects", project.name, "production", "voice-tools", job.id, "runner-status.json")
        if path.is_file() and path.stat().st_size < 128*1024:
            return json.loads(path.read_text(encoding="utf-8"))
        return {}
    policy = load_policy(project)
    return {"status": status(root), "lines": rows(project / "voice_lines.csv"), "cast": cast,
            "policy": policy, "policy_sha256": policy_digest(policy),
            "jobs": [{"id": j.id, "state": j.state, "error": j.error, "output": j.output, "progress": progress(j)} for j in jobs]}


def enqueue(root: Path, slug: str, body: dict, *, internal_generation: bool = False) -> dict:
    from mythoframe.project import project_dir
    from mythoframe.studio import rows, assert_no_active_run
    from mythoframe.storage import assert_project_revision
    from mythoframe.release_readiness import local_generation_permitted
    project = project_dir(root, slug)
    with project_lock(project):
        assert_project_revision(project, str(body.get("expected_revision") or ""))
        if not internal_generation:
            assert_no_active_run(root, slug)
        if not local_generation_permitted(project):
            raise ValueError("请先确认项目素材使用范围。")
        if not status(root)["ready"]:
            raise ValueError("本机中文声线工具尚未准备好；不会自动下载模型。")
        lines = rows(project / "voice_lines.csv")
        cast = body.get("cast")
        if not isinstance(cast, dict) or not cast or len(cast) > 30:
            raise ValueError("请为说话人选择固定声线。")
        speakers = {row.get("speaker", "") for row in lines}
        if set(cast) != speakers or any(v not in VOICES for v in cast.values()):
            raise ValueError("每位说话人都需要有效且固定的声线。")
        instruct = str(body.get("instruct") or "自然、清晰，情绪克制，只说台词。").strip()
        if not 1 <= len(instruct) <= 200:
            raise ValueError("语气说明应为 1–200 字。")
        requested = body.get("line_ids")
        if not isinstance(requested, list) or not 1 <= len(requested) <= 30 or any(type(v) is not int for v in requested):
            raise ValueError("每次选择 1–30 句台词。")
        if len(set(requested)) != len(requested):
            raise ValueError("台词编号重复。")
        chosen = [row for row in lines if int(row["line_id"]) in requested]
        if {int(row["line_id"]) for row in chosen} != set(requested):
            raise ValueError("所选台词已改变，请刷新页面。")
        frozen = [dict(line_id=int(row["line_id"]), shot_number=int(row["shot_number"]), speaker=row["speaker"],
                       text=row["text"], voice=cast[row["speaker"]], instruct=instruct,
                       seed=int(hashlib.sha256(row["speaker"].encode()).hexdigest()[:8], 16)) for row in chosen]
        if any(not x["text"].strip() or len(x["text"]) > 500 for x in frozen):
            raise ValueError("单句台词限 1–500 字。")
        payload = {"lines": frozen, "source_sha256": hashlib.sha256((project / "voice_lines.csv").read_bytes()).hexdigest()}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        store = JobStore(root)
        job = store.create_job(project_slug=slug, kind=KIND, provider="local_minimax_h3", input=payload,
            idempotency_key=f"voice-tool:{slug}:{digest}", max_concurrency=1, candidate_limit=1,
            requires_approval=False, estimated_cost="0 LOCAL")
        if job.state in {"failed", "cancelled", "interrupted"}:
            job = store.retry_job(job.id)
        atomic_write_text(project / "production/voice-cast.json", json.dumps(cast, ensure_ascii=False, indent=2)+"\n")
        return {"job_id": job.id, "state": job.state, "message": "声线试听已排队，原片声音保留。"}


def _collect(root: Path, project: Path, job, folder: Path, result: dict) -> dict:
    from mythoframe.media import import_asset, load_asset_manifest
    if result.get("phase") != "succeeded" or len(result.get("results", [])) != len(job.input["lines"]):
        raise RuntimeError("语音输出不完整。")
    imported = []
    for line, output in zip(job.input["lines"], result["results"]):
        if int(output["line_id"]) != line["line_id"] or output["file"] != f"line-{line['line_id']:04d}.wav":
            raise ValueError("语音输出与请求不匹配。")
        audio = confined_workspace_path(root, *folder.relative_to(root.resolve()).parts, output["file"])
        audio_digest = hashlib.sha256(audio.read_bytes()).hexdigest()
        if output.get("sha256") != audio_digest:
            raise ValueError("生成音频的哈希校验失败；候选不会被覆盖或采用。")
        candidate_id = f"qwen-voice-{job.id}-l{line['line_id']}"
        previous = next((c for c in load_asset_manifest(project).get("candidates", []) if c.get("candidate_id") == candidate_id), None)
        if previous:
            target = confined_workspace_path(root, "projects", project.name, *Path(previous["path"]).parts)
            if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(audio.read_bytes()).digest():
                raise ValueError("已有声线候选发生改变；不会覆盖。")
        else:
            artifact = import_asset(project, audio, "voice", candidate_id=candidate_id,
                provider="local_qwen3_tts", model=MODEL, settings=line, job_id=job.id,
                input_hash=job.input_hash, import_method="local_model", shot=line["shot_number"], line=line["line_id"],
                version=None, label="voice_preview", notes="固定声线候选；未替换原片声音，未做口型对齐。")
            target = artifact.destination
        imported.append(dict(line_id=line["line_id"], text=line["text"], speaker=line["speaker"], voice=line["voice"],
                             path=target.relative_to(project).as_posix(), duration=output["duration"], sha256=audio_digest))
    return {"clips": imported, "model": MODEL, "elapsed_seconds": result["elapsed_seconds"], "original_audio_unchanged": True}


def run(root: Path, project: Path, job, *, cancelled=None) -> dict:
    from mythoframe.local_runtime import _require_trusted_runtime, stop_managed_services, _sanitized_environment, _verified_sha256
    from mythoframe.bonsai_director import _parent_lifetime_job
    if not status(root)["ready"]:
        raise ValueError("本机中文声线工具不可用。")
    source = project / "voice_lines.csv"
    if hashlib.sha256(source.read_bytes()).hexdigest() != job.input["source_sha256"]:
        raise ValueError("台词已改变，请重新创建试听任务。")
    folder = confined_workspace_path(root, "projects", project.name, "production", "voice-tools", job.id)
    folder.mkdir(parents=True, exist_ok=True)
    cached_status, cached_request = folder / "runner-status.json", folder / "request.json"
    if cached_status.is_file() and cached_request.is_file():
        result = json.loads(cached_status.read_text(encoding="utf-8"))
        if result.get("phase") == "succeeded" and all(r.get("sha256") for r in result.get("results", [])) and json.loads(cached_request.read_text(encoding="utf-8")) == job.input:
            if cancelled and cancelled():
                raise InterruptedError("声线试听已取消，候选未采用。")
            return _collect(root, project, job, folder, result)
    def progress(phase):
        atomic_write_text(folder / "runner-status.json", json.dumps(dict(phase=phase, completed=0, total=len(job.input["lines"])))+"\n")
    progress("verifying_runtime")
    _require_trusted_runtime(root, "comfy")
    if cancelled and cancelled():
        raise InterruptedError("声线试听已取消，未加载语音模型。")
    progress("verifying_voice_weights")
    for relative, expected in (("model.safetensors", "38b1d5971bdbd982b561cccec982669a53b0537c3cf5e9bd4778ed07bb2f5137"),
                               ("speech_tokenizer/model.safetensors", "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258")):
        path = confined_workspace_path(root, ".tools", "qwen3-voice", "model", *Path(relative).parts)
        if not _verified_sha256(path, expected):
            raise RuntimeError("中文声线模型完整性校验失败；原片未改变。")
    # The shared provider concurrency prevents this from racing H3/image work.
    # Reject external work explicitly before unloading our own idle engines.
    active = [j for j in JobStore(root).list_jobs(states=("running", "waiting_external", "collecting"))
              if j.id != job.id and j.provider == "local_minimax_h3"]
    if active:
        raise ValueError("其他 GPU 任务仍在运行，请完成后重试试听。")
    stop_managed_services(root)
    request = folder / "request.json"
    atomic_write_text(request, json.dumps(job.input, ensure_ascii=False, indent=2)+"\n")
    command = [str(comfy_root(root) / "python_embeded/python.exe"), "-B", "-I",
               str(confined_workspace_path(root, "tools", "qwen_voice_runner.py")), str(request)]
    progress("loading_voice_model")
    with (folder / "runner.log").open("ab") as log:
        process = subprocess.Popen(command, cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                    env=_sanitized_environment(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    close = None
    try:
        close = _parent_lifetime_job(process)
        deadline = time.monotonic()+1200
        while process.poll() is None:
            if cancelled and cancelled():
                raise InterruptedError("声线试听已取消，原片未改变。")
            if time.monotonic() > deadline:
                raise TimeoutError("声线试听超过 20 分钟；日志已保留。")
            time.sleep(.4)
        if process.returncode:
            raise RuntimeError("本机语音生成失败；查看 production/voice-tools/ 中的 runner.log。")
        if cancelled and cancelled():
            raise InterruptedError("声线试听已取消，生成文件未采用。")
        if hashlib.sha256(source.read_bytes()).hexdigest() != job.input["source_sha256"]:
            raise ValueError("生成期间台词改变，结果未导入。")
        result = json.loads((folder / "runner-status.json").read_text(encoding="utf-8"))
        return _collect(root, project, job, folder, result)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        if close:
            close()
