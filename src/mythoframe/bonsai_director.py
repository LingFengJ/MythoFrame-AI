"""Owned, bounded, offline Bonsai directing. Reuses the verified trial weights.

No downloads, global servers, credentials or silent cloud fallback. A model
process lives only for one planning job (including its bounded repair passes).
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

from mythoframe.local_runtime import confined_workspace_path, _verified_sha256, _sanitized_environment
from mythoframe.storage import atomic_write_text

BONSAI_PROVIDER = "local_bonsai"
BONSAI_MODEL = "Ternary-Bonsai-2-27B-PTQ1_0"
MODELS = {
    "Ternary-Bonsai-2-27B-PTQ1_0.gguf": (5946648928, "53107f530aa52eb00912263ab1ee29bd199261c87cd7b4ad4ca1318c1fe33ee3"),
    "Ternary-Bonsai-2-27B-mmproj-Q8_0.gguf": (629246976, "6807ede61d570bb86ba34b756a0fa109edc33668604de867c6ea6d8f1d631903"),
}
CONTEXT = 32768


def _installation(root: Path):
    stage = confined_workspace_path(root, ".tools", "bonsai2-trial")
    record = json.loads(confined_workspace_path(root, ".tools", "bonsai2-trial", "installed.json").read_text(encoding="utf-8"))
    if record.get("server") != "runtime/llama-server.exe" or not record.get("runtime_files"):
        raise ValueError("Bonsai 安装记录不完整")
    paths = {}
    for name, (size, _) in MODELS.items():
        path = confined_workspace_path(root, ".tools", "bonsai2-trial", "models", name)
        if not path.is_file() or path.stat().st_size != size:
            raise ValueError("Bonsai 模型缺失或下载不完整")
        paths[name] = path
    runtime = {}
    for relative, digest in record["runtime_files"].items():
        if not relative.startswith("runtime/") or ".." in Path(relative).parts:
            raise ValueError("Invalid Bonsai runtime path")
        path = confined_workspace_path(root, ".tools", "bonsai2-trial", relative)
        if not path.is_file():
            raise ValueError("Bonsai 运行程序不完整")
        runtime[path] = digest
    server = stage / record["server"]
    if server not in runtime:
        raise ValueError("Missing verified Bonsai executable")
    return stage, server, paths, runtime


def bonsai_status(root: Path) -> dict:
    result = {"model": BONSAI_MODEL, "ready": False, "installed": False,
              "uses_subscription": False, "message": "本地 Bonsai 尚未安装完整"}
    try:
        _installation(root)
        result.update(ready=os.name == "nt", installed=True,
                      message="Bonsai 2 27B · 完全本地 · 不消耗 Codex 额度" if os.name == "nt" else "当前安装包只支持 Windows")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return result


def require_bonsai_ready(root: Path) -> None:
    status = bonsai_status(root)
    if not status["ready"]:
        raise ValueError(status["message"] + "；不会自动下载或改用云端。")


def _parent_lifetime_job(process):
    """Windows closes this handle on parent death, stopping just our child tree."""
    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                    ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]
    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_ulonglong * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateJobObjectW(None, None)
    info = Extended(); info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(handle, int(process._handle)):
        error = ctypes.get_last_error(); kernel.CloseHandle(handle)
        raise ctypes.WinError(error)
    return lambda: kernel.CloseHandle(handle)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("Local inference redirects are not permitted")


def _verify_listener(process, port):
    from mythoframe.local_runtime import _runtime_snapshot
    snapshot = _runtime_snapshot("bonsai", root_pid=process.pid, port=port)
    if tuple(snapshot.listeners) != (("127.0.0.1", process.pid),) or process.poll() is not None:
        raise RuntimeError("Bonsai listener is not owned by this job")


class BonsaiClient:
    def __init__(self, port, key, process, cancelled=None):
        self.port, self.key, self.process, self.cancelled = port, key, process, cancelled
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def check(self):
        if self.cancelled and self.cancelled():
            raise RuntimeError("本地导演已停止，已有文件保留。")
        if self.process.poll() is not None:
            raise RuntimeError("Bonsai 运行程序已退出，请查看本地导演日志。")

    def request(self, route, body=None, timeout=900):
        self.check()
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{route}",
            data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        with self.opener.open(request, timeout=timeout) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Bonsai response exceeds limit")
        return json.loads(raw)

    def direct(self, prompt, schema, *, evidence, images=None):
        from mythoframe.director_skills import STORYBOARD_SKILL, load_director_skill
        guidance, record = load_director_skill(STORYBOARD_SKILL)
        prompt = guidance + "\n\n" + prompt + (
            "\nOUTPUT LANGUAGE: language=zh-CN means EVERY voice_lines.text, shots.dialogue and shots.narration "
            "must be natural Chinese. Empty narration is allowed. Technical visual prompts stay English. "
            "Do not invent facts, immunity, outcomes or motivation absent from the source. Return only schema JSON.")
        content = [{"type": "text", "text": prompt}]
        for image in images or []:
            mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(image.suffix.lower())
            if not mime:
                raise ValueError("Bonsai source images must be PNG/JPG/WebP")
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(image.read_bytes()).decode()}})
        messages = [{"role": "user", "content": content}]
        body = {"model": "bonsai2", "messages": messages, "stream": False,
                "temperature": 0.25, "seed": 42, "max_tokens": 16000,
                "chat_template_kwargs": {"enable_thinking": False},
                "response_format": {"type": "json_schema", "json_schema": {"name": "production_plan", "strict": True, "schema": schema}}}
        evidence.mkdir(parents=True, exist_ok=True)
        atomic_write_text(evidence / "request.md", prompt)
        atomic_write_text(evidence / "invocation.json", json.dumps({"model": BONSAI_MODEL,
            "provider": BONSAI_PROVIDER, "context": CONTEXT, "thinking": False,
            "paid_api_fallback": False, "uses_subscription": False, "skill": record,
            "image_count": len(images or [])}, ensure_ascii=False, indent=2))
        # Worker can cancel promptly while the owned server is inside inference.
        results = queue.Queue()
        def call():
            try: results.put((True, self.request("/v1/chat/completions", body)))
            except Exception as exc: results.put((False, exc))
        thread = threading.Thread(target=call, daemon=True); thread.start()
        deadline = time.monotonic() + 910
        while True:
            self.check()
            if time.monotonic() > deadline:
                raise TimeoutError("Bonsai 生成超时，原文已保存，可重试。")
            try: ok, value = results.get(timeout=0.25); break
            except queue.Empty: pass
        if not ok:
            if isinstance(value, urllib.error.HTTPError):
                detail = value.read(2000).decode("utf-8", errors="replace")
                atomic_write_text(evidence / "diagnostic.log", detail)
                raise RuntimeError(f"Bonsai 本地推理 HTTP {value.code}；若原文过长，请按场景分段。") from value
            raise value
        atomic_write_text(evidence / "raw-response.json", json.dumps(value, ensure_ascii=False, indent=2))
        choice = value["choices"][0]
        raw = choice["message"]["content"]
        atomic_write_text(evidence / "response.json", raw)
        if choice.get("finish_reason") == "length":
            raise ValueError("Bonsai 输出达到本机预算；请缩短本集或拆分原文。不会把截断分镜当成完成。")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("Bonsai 未返回制作计划对象")
        return result


def _release_idle_media(root):
    """No prompts sent to unrelated Comfy servers; never interrupt media work."""
    from mythoframe.local_runtime import _service_state, ensure_comfy_running
    from mythoframe.comfy_h3 import _json_request
    state = _service_state(root, "comfy")
    if state.reachable:
        ensure_comfy_running(root)  # verifies listener ownership, no foreign server
        active = _json_request("GET", "/queue", timeout=3)
        if active.get("queue_running") or active.get("queue_pending"):
            raise RuntimeError("H3/图片模型正在使用显卡，请完成或停止它，再运行本地导演。")
        _json_request("POST", "/free", {"unload_models": True, "free_memory": True}, timeout=30)


@contextmanager
def bonsai_session(root: Path, evidence: Path, cancelled=None):
    require_bonsai_ready(root)
    stage, executable, paths, runtime = _installation(root)
    for name, (_, digest) in MODELS.items():
        if not _verified_sha256(paths[name], digest):
            raise ValueError("Bonsai model integrity mismatch")
    for path, digest in runtime.items():
        if not _verified_sha256(path, digest):
            raise ValueError("Bonsai runtime integrity mismatch")
    if cancelled and cancelled():
        raise RuntimeError("本地导演已停止")
    _release_idle_media(root)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]
    key = secrets.token_urlsafe(32)
    args = [str(executable), "-m", str(paths[next(iter(MODELS))]),
            "--mmproj", str(paths["Ternary-Bonsai-2-27B-mmproj-Q8_0.gguf"]),
            "--host", "127.0.0.1", "--port", str(port), "--api-key", key, "--alias", "bonsai2",
            "-ngl", "99", "-fa", "on", "-c", str(CONTEXT), "-np", "1", "-b", "512", "-ub", "128", "--jinja"]
    evidence.mkdir(parents=True, exist_ok=True)
    with (evidence / "bonsai-server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(args, cwd=stage, env=_sanitized_environment(), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        close_job = None
        try:
            close_job = _parent_lifetime_job(process)
            client = BonsaiClient(port, key, process, cancelled)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                client.check()
                try:
                    client.request("/health", timeout=2)
                    break
                except (OSError, ValueError):
                    time.sleep(0.5)
            else:
                raise TimeoutError("Bonsai 模型加载超时")
            _verify_listener(process, port)
            yield client
        finally:
            if close_job:
                close_job()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)
