"""Workspace-local runtimes used by the one-click production path.

The services are deliberately bound to loopback, use no cloud API nodes, and
are started lazily.  Model downloads remain an explicit installer step; a web
request must never turn into a surprise multi-gigabyte download.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shlex
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any


COMFY_HOST = "127.0.0.1"
COMFY_PORT = 8188
COMFY_URL = f"http://{COMFY_HOST}:{COMFY_PORT}"
COMFY_RELAY_PROFILES = frozenset({"comfy047_local", "comfy048_local"})
COMFY_IMAGE_TOOL_PROFILES = COMFY_RELAY_PROFILES | {"comfy044_local"}
COMFY_MODERN_PROFILES = COMFY_IMAGE_TOOL_PROFILES | {"comfy041_flux3"}
COMFY_PORTABLE_DIRS = {
    "comfy041_flux3": "community-upgrade-20261017",
    "comfy044_local": "community-upgrade-20261107",
    "comfy047_local": "platform-upgrade-20261206",
    "comfy048_local": "platform-upgrade-20261210",
}
OLLAMA_HOST = "127.0.0.1:11434"
OLLAMA_URL = f"http://{OLLAMA_HOST}"
OLLAMA_MODEL = "qwen3-vl:8b"
COMFY_ARCHIVE_SHA256 = "642ba5e91c5f6310b11797acf79484d2248df5e09c6bb27696a25c99e68bdb72"
OLLAMA_ARCHIVE_SHA256 = "7b4f6ce09c1f2c3b21561b323779beaf3ca3c7012f8e4522605a13cbbb19f0b8"
COMFY_PROTECTED_TREE_SHA256 = "d626e5f22dc304503dc78d3d91061a4363baf07cb827da3b3b248d4ab5b5767d"
COMFY_PROTECTED_FILE_COUNT = 56_356
OLLAMA_PROTECTED_TREE_SHA256 = "024fb962f1cfd872ed98814cb74aa05c9ea22c3eca64835f4143e48cd29b213e"
OLLAMA_PROTECTED_FILE_COUNT = 66
OLLAMA_MODEL_MANIFEST_SHA256 = "901cae73216286ea8c5aba8b46d307ff7188f737285ec500c795a12f05225d28"
OLLAMA_MODEL_MANIFEST_BYTES = 893
OLLAMA_MODEL_BLOBS = {
    "17e666fbe4f4c95d19936e9e4089c50c980df275d2937734edbe2a8e7f02eb40": 551,
    "ed12a4674d727a74ac4816c906094ea9d3119fbea46ca93288c3ce4ffbe38c55": 6_140_392_576,
    "7339fa418c9ad3e8e12e74ad0fd26a9cc4be8703f9c110728a992b193be85cb2": 11_355,
    "f6417cb1e26962991f8e875a93f3cb0f92bc9b4955e004881251ccbf934a19d2": 42,
}

RUNTIME_PROTECTED_TREES = {
    "comfy": {
        "archive_sha256": COMFY_ARCHIVE_SHA256,
        "tree_sha256": COMFY_PROTECTED_TREE_SHA256,
        "file_count": COMFY_PROTECTED_FILE_COUNT,
        "mutable_prefixes": (
            "ComfyUI/models/",
            "ComfyUI/input/",
            "ComfyUI/output/",
            "ComfyUI/temp/",
            "ComfyUI/user/",
            # Disposable cache for Comfy's non-runtime test package. Managed
            # production uses PYTHONDONTWRITEBYTECODE and never imports it;
            # the publisher's actual test source remains protected.
            "ComfyUI/tests/__pycache__/",
        ),
    },
    "ollama": {
        "archive_sha256": OLLAMA_ARCHIVE_SHA256,
        "tree_sha256": OLLAMA_PROTECTED_TREE_SHA256,
        "file_count": OLLAMA_PROTECTED_FILE_COUNT,
        "mutable_prefixes": ("models/",),
    },
}

H3_MODELS = {
    "diffusion_models": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
    "text_encoders": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "vae_video": "minimax_h3_video_vae_fp16.safetensors",
    "vae_audio": "minimax_h3_audio_vae_fp32.safetensors",
}

H3_TURBO_MODELS = {
    "fl2va_8step": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
}

UPSCALE_MODELS = {
    "realesrgan_x2": "RealESRGAN_x2plus.pth",
    "relay_x2": "relayvsr_x2_lightx2v_int8_convrot.safetensors",
}

RELAY_VAE = "relayvsr_flash_vae_x2_fp32.safetensors"
RAFT_MODEL = "raft_large_C_T_SKHT_V2-ff5fadd5.pth"

FLUX_MODELS = {
    "diffusion_models": "flux3-image-klein-int8-convrot.safetensors",
    "text_encoders": "qwen3vl_4b_int8_convrot.safetensors",
    "vae": "flux2-vae.safetensors",
}

LEGACY_FLUX_MODELS = {
    "diffusion_models": "flux-2-klein-4b-fp8.safetensors",
    "text_encoders": "qwen_3_4b.safetensors",
    "vae": "flux2-vae.safetensors",
}

MODEL_SHA256 = {
    "raft_large_C_T_SKHT_V2-ff5fadd5.pth": "ff5fadd56d26b40647388883af1547351ea17868b765c05b27231e72dd16a322",
    "relayvsr_x2_lightx2v_int8_convrot.safetensors": "240e75e0c17cf2845d559b25254a230ff7458f81449d7a8c5e7e3fb8275c7b3c",
    "relayvsr_flash_vae_x2_fp32.safetensors": "b5bb0339acb5b52545911ea29a51b4c5b805776a779222b5a14591571f42e21c",
    "flux3-image-klein-int8-convrot.safetensors": "847d8933548afd93df4af2cac2498e70891bf28d9dae06d695f536992e168fe2",
    "qwen3vl_4b_int8_convrot.safetensors": "32de113cbf8282b02cbff0794b637b9d6676da09314a1db5a30bcea9bf4ee01c",
    "minimax_h3_fl2va_pruned_int8_convrot.safetensors": "e889202c41dafb67b10d67b97f0d8541508036a6090af23425a5c2615d03c47a",
    "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors": "35a88d51044231fe332301d7a62aa81e3f2cba62febeb446e2c1e3e0ef76f2c6",
    "minimax_h3_video_vae_fp16.safetensors": "7c1f131492e7eddacaac9069a61b81bdd39de5cc96561e677c5eab1cdce5e522",
    "minimax_h3_audio_vae_fp32.safetensors": "8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48",
    "flux-2-klein-4b-fp8.safetensors": "97ed34fe0567e436200f2faee3939b88f2b5d99f8af2a4dc16532c4245c0ccb6",
    "qwen_3_4b.safetensors": "6c671498573ac2f7a5501502ccce8d2b08ea6ca2f661c458e708f36b36edfc5a",
    "flux2-vae.safetensors": "d64f3a68e1cc4f9f4e29b6e0da38a0204fe9a49f2d4053f0ec1fa1ca02f9c4b5",
    "RealESRGAN_x2plus.pth": "49fafd45f8fd7aa8d31ab2a22d14d91b536c34494a5cfe31eb5d89c2fa266abb",
    "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors": "2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e",
}


@dataclass(frozen=True)
class ServiceState:
    service: str
    installed: bool
    reachable: bool
    managed: bool
    detail: str


_LOCK = threading.RLock()
_PROCESSES: dict[tuple[str, str], "_ManagedProcess"] = {}
_ATEXIT_ROOTS: set[str] = set()
_VERIFIED_FILES: dict[tuple[str, int, int, str], bool] = {}
_FILE_DIGESTS: dict[tuple[str, int, int, int], str] = {}
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class _ManagedProcess:
    pid: int
    creation_id: str
    popen: subprocess.Popen[bytes] | None = None
    reattached: bool = False


@dataclass(frozen=True)
class _ProcessFacts:
    pid: int
    parent_pid: int
    executable: str
    command_line: str
    creation_id: str


@dataclass(frozen=True)
class _RuntimeSnapshot:
    listeners: tuple[tuple[str, int], ...]
    processes: dict[int, _ProcessFacts]


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    try:
        facts = path.lstat()
    except FileNotFoundError:
        return False
    reparse = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return bool(int(getattr(facts, "st_file_attributes", 0)) & reparse)


def path_is_link_or_junction(path: Path) -> bool:
    """Public fail-closed link/reparse predicate for local-runtime adapters."""

    return _is_link_or_junction(Path(path))


def confined_workspace_path(workspace_root: Path, *parts: str) -> Path:
    """Return a workspace child only when no existing component is a link/reparse point."""

    workspace = Path(workspace_root).resolve()
    candidate = workspace.joinpath(*parts)
    try:
        relative = candidate.relative_to(workspace)
        candidate.resolve().relative_to(workspace)
    except ValueError as exc:
        raise ValueError("Local runtime path escaped the workspace.") from exc
    current = workspace
    for part in relative.parts:
        current /= part
        if _is_link_or_junction(current):
            raise ValueError(
                f"Local runtime paths cannot pass through a symlink, junction, or reparse point: {current}"
            )
    return candidate


def comfy_root(workspace_root: Path) -> Path:
    return comfy_profile_root(workspace_root, comfy_profile(workspace_root))


def comfy_profile_root(workspace_root: Path, profile: str) -> Path:
    directory = COMFY_PORTABLE_DIRS.get(profile)
    if directory:
        return confined_workspace_path(workspace_root, ".tools", directory, "ComfyUI_windows_portable")
    return confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable")


def comfy_profile(workspace_root: Path) -> str:
    marker = confined_workspace_path(workspace_root, ".mythoframe", "runtime-profile.json")
    if not marker.exists():
        return "legacy032"
    if not marker.is_file() or marker.stat().st_size > 4096:
        raise RuntimeError("Invalid local runtime profile file")
    value = json.loads(marker.read_text(encoding="utf-8"))
    if value.get("schema_version") != 1 or value.get("profile") not in COMFY_MODERN_PROFILES:
        raise RuntimeError("Unknown local runtime profile; repair the installed profile")
    return value["profile"]


def _runtime_spec(workspace_root: Path, service: str) -> dict[str, Any]:
    if service == "comfy" and comfy_profile(workspace_root) == "comfy048_local":
        from mythoframe.runtime048 import COMFY048_SPEC
        return COMFY048_SPEC
    if service == "comfy" and comfy_profile(workspace_root) == "comfy047_local":
        from mythoframe.runtime047 import COMFY047_SPEC
        return COMFY047_SPEC
    if service == "comfy" and comfy_profile(workspace_root) == "comfy044_local":
        from mythoframe.runtime044 import COMFY044_SPEC
        return COMFY044_SPEC
    if service == "comfy" and comfy_profile(workspace_root) == "comfy041_flux3":
        from mythoframe.runtime041 import COMFY041_SPEC
        return COMFY041_SPEC
    return RUNTIME_PROTECTED_TREES[service]


def _comfy_model_config(root: Path, *, profile: str | None = None) -> tuple[Path, str]:
    profile = profile or comfy_profile(root)
    modern = profile in COMFY_IMAGE_TOOL_PROFILES
    config_name = f"{profile.removesuffix('_local')}-model-paths.yaml" if modern else "comfy041-model-paths.yaml"
    path = confined_workspace_path(root, ".mythoframe", config_name)
    legacy = confined_workspace_path(root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models")
    images = confined_workspace_path(root, ".tools", "community-upgrade-20261017", "models")
    text = ("shared:\n  base_path: " + json.dumps(legacy.as_posix()) +
            ("\n  checkpoints: checkpoints" if modern else "") +
            "\n  diffusion_models: diffusion_models\n  text_encoders: text_encoders\n  vae: vae\n  loras: loras\n  upscale_models: upscale_models\n" +
            "images:\n  base_path: " + json.dumps(images.as_posix()) +
            "\n  diffusion_models: diffusion_models\n  text_encoders: text_encoders\n  vae: vae\n")
    if modern:
        new = confined_workspace_path(root, ".tools", "community-upgrade-20261107", "models")
        text += ("new:\n  base_path: " + json.dumps(new.as_posix()) +
                 "\n  checkpoints: checkpoints\n  diffusion_models: diffusion_models\n  text_encoders: text_encoders\n  vae: vae\n  loras: loras\n")
    if profile in COMFY_RELAY_PROFILES:
        relay = confined_workspace_path(root, ".tools", "community-upgrade-20261115", "models")
        text += ("relay:\n  base_path: " + json.dumps(relay.as_posix()) +
                 "\n  diffusion_models: diffusion_models\n  vae: vae\n")
    if profile == "comfy048_local":
        tools_store = confined_workspace_path(root, ".tools", COMFY_PORTABLE_DIRS[profile], "models")
        text += ("upgraded:\n  base_path: " + json.dumps(tools_store.as_posix()) +
                 "\n  background_removal: background_removal\n")
    return path, text


def ollama_root(workspace_root: Path) -> Path:
    return confined_workspace_path(workspace_root, ".tools", "ollama")


def _service_command(workspace_root: Path, service: str) -> list[str]:
    root = Path(workspace_root).resolve()
    if service == "comfy":
        if comfy_profile(root) in COMFY_MODERN_PROFILES:
            portable = comfy_root(root)
            config, _text = _comfy_model_config(root)
            return [str(portable / "python_embeded/python.exe"),
                    *(["-B"] if comfy_profile(root) in COMFY_IMAGE_TOOL_PROFILES else []),
                    "-I", str(portable / "ComfyUI/main.py"),
                    "--windows-standalone-build", "--listen", COMFY_HOST, "--port", str(COMFY_PORT),
                    "--disable-auto-launch", "--disable-all-custom-nodes", "--offline", "--disable-partner-nodes",
                    "--lowvram", "--async-offload", "2", "--fast-disk", "--cache-none", "--use-ck-attention",
                    "--reserve-vram", "1.5", "--preview-method", "none", "--extra-model-paths-config", str(config)]
        return [
            str(confined_workspace_path(root, ".tools", "ComfyUI_windows_portable", "python_embeded", "python.exe")),
            "-s",
            str(confined_workspace_path(root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "main.py")),
            "--windows-standalone-build",
            "--listen",
            COMFY_HOST,
            "--port",
            str(COMFY_PORT),
            "--disable-auto-launch",
            "--disable-api-nodes",
            "--lowvram",
            "--async-offload",
            "2",
            "--fast-disk",
            "--cache-none",
            "--use-ck-attention",
            "--reserve-vram",
            "1.5",
            "--preview-method",
            "none",
        ]
    if service == "ollama":
        return [str(confined_workspace_path(root, ".tools", "ollama", "ollama.exe")), "serve"]
    raise ValueError(f"Unknown local runtime: {service}")


def local_runtime_status(workspace_root: Path) -> dict[str, Any]:
    from mythoframe.bonsai_director import bonsai_status
    root = workspace_root.resolve()
    comfy = _service_state(root, "comfy")
    ollama = _service_state(root, "ollama")
    model_paths = h3_model_paths(root)
    flux_paths = flux_model_paths(root)
    upscale_paths = upscale_model_paths(root)
    turbo_paths = h3_turbo_model_paths(root)
    h3_files = {
        name: _file_payload(path) for name, path in model_paths.items()
    }
    flux_files = {
        name: _file_payload(path) for name, path in flux_paths.items()
    }
    upscale_files = {
        name: _file_payload(path) for name, path in upscale_paths.items()
    }
    turbo_files = {name: _file_payload(path) for name, path in turbo_paths.items()}
    ollama_models = _ollama_models() if ollama.reachable and ollama.managed else []
    ollama_model_installed = _ollama_model_files_present(root, OLLAMA_MODEL)
    return {
        "runtime_profile": comfy_profile(root),
        "profile": {
            "id": "rtx4080_laptop_12gb",
            "video": "MiniMax H3 Base FL2VA INT8/NVFP4",
            "image": "FLUX 3 Image Klein distilled INT8",
            "planning": "codex_director",
            "optional_offline_planning": OLLAMA_MODEL,
            "generation_profile": "balanced",
            "generation_resolution": "960x544",
            "video_resolution": "1920x1080",
            "upscaler": "RelayVSR x2" if comfy_profile(root) in COMFY_RELAY_PROFILES else "RealESRGAN x2 Plus",
            "video_fps": 24,
            "default_shot_seconds": 5,
            "max_shot_seconds": 15,
            "concurrency": 1,
            "comfy_flags": [
                "--lowvram",
                "--async-offload",
                "2",
                "--fast-disk",
                "--cache-none",
                "--use-ck-attention",
                "--reserve-vram",
                "1.5",
                "--preview-method",
                "none",
                *(["--disable-all-custom-nodes", "--offline", "--disable-partner-nodes"]
                  if comfy_profile(root) in COMFY_MODERN_PROFILES else ["--disable-api-nodes"]),
            ],
        },
        "services": {
            "comfy": vars(comfy),
            "ollama": vars(ollama),
        },
        "models": {
            "relay": {name: _file_payload(path) for name, path in relay_model_paths(root).items()},
            "bonsai": bonsai_status(root),
            "h3": h3_files,
            "flux2_klein": flux_files,
            "flux3_image_klein": flux_files,
            "upscaler": upscale_files,
            "h3_turbo": turbo_files,
            "ollama": {
                "name": OLLAMA_MODEL,
                "required": False,
                "installed": ollama_model_installed,
                "available": ollama_models,
            },
        },
        "ready": (
            comfy.installed
            and (not comfy.reachable or comfy.managed)
            and all(item["present"] for item in h3_files.values())
            and all(item["present"] for item in upscale_files.values())
            and (comfy_profile(root) not in COMFY_RELAY_PROFILES or all(path.is_file() for path in relay_model_paths(root).values()))
        ),
        # Video generation does not use the optional offline planner. Keep its
        # readiness separate so deleting its weights cannot disable H3/Luna.
        "offline_planning_ready": (
            ollama.installed
            and ollama_model_installed
            and (not ollama.reachable or ollama.managed)
        ),
        "image_ready": (
            all(item["present"] for item in flux_files.values())
            and comfy_profile(root) in COMFY_MODERN_PROFILES
            and (not comfy.reachable or comfy.managed)
        ),
        "turbo_ready": all(item["present"] for item in turbo_files.values()),
        "urls": {"comfy": COMFY_URL, "ollama": OLLAMA_URL},
    }


def _ollama_manifest_path(workspace_root: Path, model: str) -> Path:
    """Return Ollama's workspace-local manifest path without starting Ollama."""

    name, _, tag = model.partition(":")
    return confined_workspace_path(
        workspace_root,
        ".tools",
        "ollama",
        "models",
        "manifests",
        "registry.ollama.ai",
        "library",
        name,
        tag or "latest",
    )


def h3_model_paths(workspace_root: Path) -> dict[str, Path]:
    return {
        "diffusion": confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "diffusion_models", H3_MODELS["diffusion_models"]),
        "text_encoder": confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "text_encoders", H3_MODELS["text_encoders"]),
        "video_vae": confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "vae", H3_MODELS["vae_video"]),
        "audio_vae": confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "vae", H3_MODELS["vae_audio"]),
    }


def flux_model_paths(workspace_root: Path) -> dict[str, Path]:
    return {
        "diffusion": confined_workspace_path(workspace_root, ".tools", "community-upgrade-20261017", "models", "diffusion_models", FLUX_MODELS["diffusion_models"]),
        "text_encoder": confined_workspace_path(workspace_root, ".tools", "community-upgrade-20261017", "models", "text_encoders", FLUX_MODELS["text_encoders"]),
        "vae": confined_workspace_path(workspace_root, ".tools", "ComfyUI_windows_portable", "ComfyUI", "models", "vae", FLUX_MODELS["vae"]),
    }


def upscale_model_paths(workspace_root: Path) -> dict[str, Path]:
    return {
        "realesrgan_x2": confined_workspace_path(
            workspace_root,
            ".tools",
            "ComfyUI_windows_portable",
            "ComfyUI",
            "models",
            "upscale_models",
            UPSCALE_MODELS["realesrgan_x2"],
        ),
    }


def relay_model_paths(workspace_root: Path) -> dict[str, Path]:
    base = confined_workspace_path(workspace_root, ".tools", "community-upgrade-20261115", "models")
    return {
        "relay_x2": confined_workspace_path(workspace_root, *base.relative_to(workspace_root.resolve()).parts, "diffusion_models", UPSCALE_MODELS["relay_x2"]),
        "relay_vae": confined_workspace_path(workspace_root, *base.relative_to(workspace_root.resolve()).parts, "vae", RELAY_VAE),
    }


def h3_turbo_model_paths(workspace_root: Path) -> dict[str, Path]:
    return {
        "fl2va_8step": confined_workspace_path(
            workspace_root,
            ".tools",
            "ComfyUI_windows_portable",
            "ComfyUI",
            "models",
            "loras",
            H3_TURBO_MODELS["fl2va_8step"],
        ),
    }


def ensure_comfy_running(workspace_root: Path, *, timeout: float = 90.0) -> None:
    root = workspace_root.resolve()
    reachable = _json_get(f"{COMFY_URL}/system_stats", timeout=2.0) is not None
    if reachable:
        managed = _managed_process(root, "comfy") or _reattach_managed_service(root, "comfy")
        if managed is not None:
            _validate_managed_listener(root, "comfy", managed)
            return
        raise RuntimeError(
            f"ComfyUI port {COMFY_PORT} is occupied by a process this MythoFrame launch did not start. "
            "Stop that service before local generation so private inputs are never sent to an unverified process."
        )
    if _managed_process(root, "comfy") is not None:
        _wait_for_managed_json(root, "comfy", f"{COMFY_URL}/system_stats", timeout, "ComfyUI")
        return
    portable = comfy_root(root)
    _require_trusted_runtime(root, "comfy")
    python = portable / "python_embeded/python.exe"
    main = portable / "ComfyUI/main.py"
    if not python.is_file() or not main.is_file():
        raise RuntimeError(
            "ComfyUI is not installed. See docs/local-studio.md, then refresh Local AI status."
        )
    log_root = confined_workspace_path(root, ".mythoframe", "logs")
    log_root.mkdir(parents=True, exist_ok=True)
    if comfy_profile(root) in COMFY_MODERN_PROFILES:
        from mythoframe.storage import atomic_write_text
        config, text = _comfy_model_config(root)
        atomic_write_text(config, text)
    command = _service_command(root, "comfy")
    _start_managed(
        root,
        "comfy",
        command,
        portable,
        confined_workspace_path(root, ".mythoframe", "logs", "comfyui.log"),
        environment=_sanitized_environment(),
    )
    _wait_for_managed_json(root, "comfy", f"{COMFY_URL}/system_stats", timeout, "ComfyUI")


def ensure_ollama_running(workspace_root: Path, *, timeout: float = 30.0) -> None:
    root = workspace_root.resolve()
    reachable = _json_get(f"{OLLAMA_URL}/api/version", timeout=2.0) is not None
    if reachable:
        managed = _managed_process(root, "ollama") or _reattach_managed_service(root, "ollama")
        if managed is not None:
            _validate_managed_listener(root, "ollama", managed)
            return
        raise RuntimeError(
            "Ollama port 11434 is occupied by a process this MythoFrame launch did not start. "
            "Stop that service before local planning so private inputs are never sent to an unverified process."
        )
    if _managed_process(root, "ollama") is not None:
        _wait_for_managed_json(root, "ollama", f"{OLLAMA_URL}/api/version", timeout, "Ollama")
        return
    _require_trusted_runtime(root, "ollama")
    executable = confined_workspace_path(root, ".tools", "ollama", "ollama.exe")
    if not executable.is_file():
        raise RuntimeError(
            "The optional legacy Ollama runtime is not installed."
        )
    log_root = confined_workspace_path(root, ".mythoframe", "logs")
    log_root.mkdir(parents=True, exist_ok=True)
    environment = _sanitized_environment()
    environment["OLLAMA_HOST"] = OLLAMA_HOST
    environment["OLLAMA_MODELS"] = str(ollama_root(root) / "models")
    environment["OLLAMA_KEEP_ALIVE"] = "0"
    environment["OLLAMA_NO_CLOUD"] = "1"
    environment["OLLAMA_NOHISTORY"] = "1"
    # An empty allow-list prevents browser origins/extensions from treating the
    # unauthenticated loopback model API as a cross-origin service.
    environment["OLLAMA_ORIGINS"] = ""
    _start_managed(
        root,
        "ollama",
        _service_command(root, "ollama"),
        ollama_root(root),
        confined_workspace_path(root, ".mythoframe", "logs", "ollama.log"),
        environment=environment,
    )
    _wait_for_managed_json(root, "ollama", f"{OLLAMA_URL}/api/version", timeout, "Ollama")


def stop_managed_services(workspace_root: Path) -> None:
    root = Path(workspace_root).resolve()
    for service, url in (
        ("comfy", f"{COMFY_URL}/system_stats"),
        ("ollama", f"{OLLAMA_URL}/api/version"),
    ):
        if _managed_process(root, service) is None and _json_get(url, timeout=0.6) is not None:
            _reattach_managed_service(root, service)
    resolved = str(root).lower()
    with _LOCK:
        keys = [key for key in _PROCESSES if key[0] == resolved]
        processes = [(key, _PROCESSES[key]) for key in keys]
    for key, process in reversed(processes):
        service = key[1]
        _require_trusted_runtime(root, service)
        _validate_managed_listener(root, service, process)
        _terminate_process_tree(service, process)
        with _LOCK:
            _PROCESSES.pop(key, None)
        _remove_service_identity(root, service)


def _stop_managed_services_at_exit(workspace_root: Path) -> None:
    """Stop only processes verified and launched/reattached in this interpreter.

    Python shuts down thread executors before some user atexit callbacks, so the
    full protected-tree rehash used by the public Stop action is unavailable at
    that point. Every process in this in-memory map already crossed that trust
    boundary; exact PID/creation/listener validation still prevents a broad kill.
    """

    root = Path(workspace_root).resolve()
    resolved = str(root).lower()
    with _LOCK:
        processes = [
            (key, process)
            for key, process in _PROCESSES.items()
            if key[0] == resolved
    ]
    for key, process in reversed(processes):
        service = key[1]
        try:
            _validate_managed_listener(root, service, process)
            _terminate_process_tree(service, process)
        except (OSError, RuntimeError, ValueError):
            # Preserve the durable identity when shutdown cannot prove the
            # exact process is gone. A later app launch can then safely
            # reattach and stop/recover its own orphan instead of treating the
            # verified workspace process as a foreign listener.
            continue
        with _LOCK:
            _PROCESSES.pop(key, None)
        try:
            _remove_service_identity(root, service)
        except (OSError, RuntimeError, ValueError):
            pass


def require_h3_models(workspace_root: Path) -> None:
    _require_verified_models(h3_model_paths(workspace_root), "MiniMax H3")


def require_flux_models(workspace_root: Path) -> None:
    _require_verified_models(flux_model_paths(workspace_root), "FLUX 3 Image Klein")


def require_shared_image_encoder_vae(workspace_root: Path) -> None:
    paths=flux_model_paths(workspace_root)
    _require_verified_models({key:paths[key] for key in ("text_encoder","vae")},"Shared image encoder/VAE")


def require_upscale_models(workspace_root: Path) -> None:
    _require_verified_models(upscale_model_paths(workspace_root), "RealESRGAN")


def require_relay_models(workspace_root: Path) -> None:
    _require_verified_models(relay_model_paths(workspace_root), "RelayVSR x2")


def require_deflicker_model(workspace_root: Path) -> None:
    portable = comfy_root(workspace_root)
    path = confined_workspace_path(workspace_root, *portable.relative_to(workspace_root.resolve()).parts,
                                   "ComfyUI", "models", "optical_flow", RAFT_MODEL)
    _require_verified_models({"raft": path}, "Video deflicker")


def require_h3_turbo_models(workspace_root: Path) -> None:
    _require_verified_models(h3_turbo_model_paths(workspace_root), "MiniMax H3 Turbo LoRA")


def require_ollama_model(workspace_root: Path, model: str = OLLAMA_MODEL) -> None:
    _require_verified_ollama_model(workspace_root, model)
    ensure_ollama_running(workspace_root)
    models = _ollama_models()
    if model not in models:
        raise RuntimeError(
            f"Optional offline planning model {model} is not installed. "
            "Choose another ready planner or install the optional legacy runtime."
        )


def _service_state(root: Path, service: str) -> ServiceState:
    if service == "comfy":
        executable = comfy_root(root) / "python_embeded" / "python.exe"
        url = f"{COMFY_URL}/system_stats"
    else:
        executable = ollama_root(root) / "ollama.exe"
        url = f"{OLLAMA_URL}/api/version"
    installed = False
    if executable.is_file():
        try:
            _require_runtime_manifest(root, service)
            installed = True
        except (OSError, RuntimeError, ValueError):
            installed = False
    reachable = _json_get(url, timeout=0.6) is not None
    process = _managed_process(root, service)
    if reachable and process is None:
        process = _reattach_managed_service(root, service)
    managed = process is not None
    if reachable and managed:
        detail = "running on loopback (workspace-managed and PID-verified)"
    elif reachable:
        detail = "foreign loopback listener blocked"
    else:
        detail = "installed; starts on demand" if installed else (
            "unverified or tampered runtime; reinstall required" if executable.is_file() else "not installed"
        )
    return ServiceState(service, installed, reachable, managed, detail)


def _start_managed(
    root: Path,
    service: str,
    command: list[str],
    cwd: Path,
    log_path: Path,
    *,
    environment: dict[str, str] | None = None,
) -> None:
    key = (str(root).lower(), service)
    with _LOCK:
        current = _PROCESSES.get(key)
        if current is not None and _managed_process(root, service) is not None:
            return
        log = log_path.open("ab")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        finally:
            log.close()
        managed = _ManagedProcess(pid=process.pid, creation_id="", popen=process)
        _PROCESSES[key] = managed
        # Persist the exact root PID/creation/command identity before waiting
        # for the API listener. A hard crash during model-engine startup can
        # then be reattached once that same process later binds the port.
        try:
            deadline = time.monotonic() + 10.0
            facts: _ProcessFacts | None = None
            while time.monotonic() < deadline and process.poll() is None:
                snapshot = _runtime_snapshot(service, root_pid=process.pid)
                candidate = snapshot.processes.get(process.pid)
                if candidate is not None and _managed_root_matches(root, service, managed, candidate):
                    facts = candidate
                    break
                time.sleep(0.1)
            if facts is None:
                raise RuntimeError(
                    f"Managed {service} root process identity could not be verified after launch."
                )
            managed.creation_id = facts.creation_id
            _write_service_identity(root, service, managed, facts)
        except Exception:
            _PROCESSES.pop(key, None)
            _terminate_process_tree(service, managed)
            try:
                _remove_service_identity(root, service)
            except (OSError, RuntimeError, ValueError):
                pass
            raise
        root_key = str(root.resolve()).lower()
        if root_key not in _ATEXIT_ROOTS:
            atexit.register(_stop_managed_services_at_exit, root.resolve())
            _ATEXIT_ROOTS.add(root_key)


def _managed_process(root: Path, service: str) -> _ManagedProcess | None:
    key = (str(root.resolve()).lower(), service)
    with _LOCK:
        process = _PROCESSES.get(key)
        if process is None:
            return None
        if process.popen is not None:
            if process.popen.poll() is not None:
                _PROCESSES.pop(key, None)
                return None
        elif not _process_identity_alive(service, process.pid, process.creation_id):
            _PROCESSES.pop(key, None)
            return None
        return process


def _windows_directory() -> Path:
    if os.name != "nt":
        raise RuntimeError("Durable local-engine ownership is supported only on Windows.")
    import ctypes

    buffer = ctypes.create_unicode_buffer(32_768)
    length = ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer))
    if length < 1 or length >= len(buffer):
        raise RuntimeError("Windows directory could not be resolved safely.")
    return Path(buffer.value)


def _windows_process_parents() -> dict[int, int]:
    """Read the process parent table without the machine-wide WMI latency."""

    import ctypes
    from ctypes import wintypes

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_snapshot = kernel32.CreateToolhelp32Snapshot
    create_snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    create_snapshot.restype = wintypes.HANDLE
    process_first = kernel32.Process32FirstW
    process_first.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_first.restype = wintypes.BOOL
    process_next = kernel32.Process32NextW
    process_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    process_next.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    snapshot = create_snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        raise RuntimeError("Windows process snapshot could not be opened safely.")
    parents: dict[int, int] = {}
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        available = bool(process_first(snapshot, ctypes.byref(entry)))
        while available:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            available = bool(process_next(snapshot, ctypes.byref(entry)))
    finally:
        close_handle(snapshot)
    return parents


def _windows_process_facts(pid: int, parent_pid: int) -> _ProcessFacts | None:
    """Read one process's immutable identity and command through Win32/NT APIs."""

    import ctypes
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    query_path = kernel32.QueryFullProcessImageNameW
    query_path.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query_path.restype = wintypes.BOOL
    get_times = kernel32.GetProcessTimes
    get_times.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    get_times.restype = wintypes.BOOL
    handle = open_process(0x1000 | 0x0400 | 0x0010, False, pid)
    if not handle:
        return None
    try:
        path_buffer = ctypes.create_unicode_buffer(32_768)
        path_length = wintypes.DWORD(len(path_buffer))
        if not query_path(handle, 0, path_buffer, ctypes.byref(path_length)):
            raise RuntimeError(f"Windows executable identity could not be read for PID {pid}.")
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not get_times(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            raise RuntimeError(f"Windows creation identity could not be read for PID {pid}.")
        filetime = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        creation_id = str(filetime + 504_911_232_000_000_000)

        ntdll = ctypes.WinDLL("ntdll")
        query_process = ntdll.NtQueryInformationProcess
        query_process.argtypes = [
            wintypes.HANDLE,
            wintypes.ULONG,
            wintypes.LPVOID,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        query_process.restype = wintypes.LONG
        required = wintypes.ULONG()
        query_process(handle, 60, None, 0, ctypes.byref(required))
        if required.value <= ctypes.sizeof(UnicodeString) or required.value > 1024 * 1024:
            raise RuntimeError(f"Windows command identity size is invalid for PID {pid}.")
        command_buffer = ctypes.create_string_buffer(required.value)
        status = query_process(
            handle,
            60,
            command_buffer,
            required.value,
            ctypes.byref(required),
        )
        if status < 0:
            raise RuntimeError(f"Windows command identity could not be read for PID {pid}.")
        command_value = UnicodeString.from_buffer(command_buffer)
        if command_value.Length > command_value.MaximumLength or command_value.Length % 2:
            raise RuntimeError(f"Windows command identity is malformed for PID {pid}.")
        command_line = ctypes.wstring_at(command_value.Buffer, command_value.Length // 2)
        return _ProcessFacts(
            pid=pid,
            parent_pid=parent_pid,
            executable=path_buffer.value,
            command_line=command_line,
            creation_id=creation_id,
        )
    finally:
        close_handle(handle)


def _runtime_snapshot(service: str, *, root_pid: int | None = None, port: int | None = None) -> _RuntimeSnapshot:
    if service == "bonsai" and isinstance(port, int) and 0 < port < 65536:
        pass
    elif service == "comfy":
        port = COMFY_PORT
    elif service == "ollama":
        port = int(OLLAMA_HOST.rsplit(":", 1)[1])
    else:
        raise ValueError(f"Unknown local runtime: {service}")
    windows = _windows_directory()
    netstat = windows / "System32" / "netstat.exe"
    if not netstat.is_file():
        raise RuntimeError("Trusted Windows TCP listener inspection is unavailable.")
    listener_result = subprocess.run(
        [str(netstat), "-ano", "-p", "tcp"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=8,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=_sanitized_environment(),
    )
    if listener_result.returncode or len(listener_result.stdout) > 4 * 1024 * 1024:
        raise RuntimeError("Windows TCP listener inspection failed.")
    listeners: list[tuple[str, int]] = []
    for raw_line in listener_result.stdout.decode("utf-8", errors="replace").splitlines():
        fields = raw_line.split()
        if len(fields) < 5 or fields[0].upper() != "TCP" or fields[-2].upper() != "LISTENING":
            continue
        address, separator, observed_port = fields[1].rpartition(":")
        if not separator or observed_port != str(port):
            continue
        address = address.strip("[]")
        try:
            listener_pid = int(fields[-1])
        except ValueError:
            continue
        if address in {"127.0.0.1", "0.0.0.0", "::", "::1"} and listener_pid > 0:
            listeners.append((address, listener_pid))
    seed_pids = sorted(
        {
            value
            for value in [root_pid, *(pid for _address, pid in listeners)]
            if isinstance(value, int) and value > 0
        }
    )
    parents = _windows_process_parents()
    processes: dict[int, _ProcessFacts] = {}
    pending = list(seed_pids)
    seen: set[int] = set()
    while pending and len(seen) < 64:
        pid = pending.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        parent_pid = parents.get(pid, 0)
        facts = _windows_process_facts(pid, parent_pid)
        if facts is None:
            continue
        processes[pid] = facts
        if pid != root_pid and parent_pid > 0:
            pending.append(parent_pid)
    return _RuntimeSnapshot(tuple(listeners), processes)


def _split_command_line(value: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(value, posix=False)
    import ctypes

    argc = ctypes.c_int()
    command_to_argv = ctypes.windll.shell32.CommandLineToArgvW
    command_to_argv.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    command_to_argv.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = command_to_argv(value, ctypes.byref(argc))
    if not argv:
        raise RuntimeError("Managed runtime command line could not be parsed.")
    try:
        return [argv[index] for index in range(argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


def _command_matches(actual: str, expected: list[str]) -> bool:
    try:
        observed = _split_command_line(actual)
    except (OSError, RuntimeError, ValueError):
        return False
    if len(observed) != len(expected):
        return False
    for left, right in zip(observed, expected):
        if Path(right).is_absolute():
            if os.path.normcase(os.path.abspath(left)) != os.path.normcase(os.path.abspath(right)):
                return False
        elif left != right:
            return False
    return True


def _process_descends_from(
    processes: dict[int, _ProcessFacts], pid: int, root_pid: int
) -> bool:
    seen: set[int] = set()
    current = pid
    for _depth in range(64):
        if current == root_pid:
            return True
        if current < 1 or current in seen or current not in processes:
            return False
        seen.add(current)
        current = processes[current].parent_pid
    return False


def _validate_managed_listener(
    root: Path, service: str, managed: _ManagedProcess
) -> _ProcessFacts:
    if service == "comfy" and comfy_profile(root) in COMFY_MODERN_PROFILES:
        config, expected = _comfy_model_config(root)
        if not config.is_file() or config.read_text(encoding="utf-8") != expected:
            raise RuntimeError("Managed Comfy model paths differ from the installed profile")
    snapshot = _runtime_snapshot(service, root_pid=managed.pid)
    if len(snapshot.listeners) != 1 or snapshot.listeners[0][0] != "127.0.0.1":
        raise RuntimeError(
            f"Managed {service} does not own exactly one 127.0.0.1 listener on its fixed port."
        )
    listener_pid = snapshot.listeners[0][1]
    facts = snapshot.processes.get(managed.pid)
    if (
        facts is None
        or not _process_descends_from(snapshot.processes, listener_pid, managed.pid)
        or not _managed_root_matches(root, service, managed, facts)
    ):
        raise RuntimeError(
            f"The {service} listener PID/process tree does not match the workspace-managed runtime."
        )
    return facts


def _managed_root_matches(
    root: Path, service: str, managed: _ManagedProcess, facts: _ProcessFacts
) -> bool:
    expected = _service_command(root, service)
    return bool(
        facts.executable
        and facts.creation_id
        and os.path.normcase(os.path.abspath(facts.executable))
        == os.path.normcase(os.path.abspath(expected[0]))
        and _command_matches(facts.command_line, expected)
        and (not managed.creation_id or facts.creation_id == managed.creation_id)
    )


def _service_identity_path(root: Path, service: str) -> Path:
    return confined_workspace_path(root, ".mythoframe", "local-services", f"{service}.json")


def _write_service_identity(
    root: Path, service: str, managed: _ManagedProcess, facts: _ProcessFacts
) -> None:
    path = _service_identity_path(root, service)
    path.parent.mkdir(parents=True, exist_ok=True)
    confined_workspace_path(root, ".mythoframe", "local-services")
    value = {
        "schema_version": 1,
        "service": service,
        "workspace": str(root.resolve()),
        "root_pid": managed.pid,
        "root_creation_id": facts.creation_id,
        "command_sha256": hashlib.sha256(
            subprocess.list2cmdline(_service_command(root, service)).encode("utf-8")
        ).hexdigest(),
        "protected_tree_sha256": _runtime_spec(root, service)["tree_sha256"],
    }
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_service_identity(root: Path, service: str) -> dict[str, Any] | None:
    path = _service_identity_path(root, service)
    if not path.exists():
        return None
    if path_is_link_or_junction(path) or not path.is_file():
        raise RuntimeError(f"Managed {service} identity is not a regular workspace file.")
    raw = path.read_bytes()
    if len(raw) > 64 * 1024:
        raise RuntimeError(f"Managed {service} identity is too large.")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Managed {service} identity is invalid.") from exc
    return value if isinstance(value, dict) else None


def _reattach_managed_service(root: Path, service: str) -> _ManagedProcess | None:
    try:
        value = _read_service_identity(root, service)
        if value is None:
            return None
        _require_trusted_runtime(root, service)
        expected_command = subprocess.list2cmdline(_service_command(root, service))
        if (
            value.get("schema_version") != 1
            or value.get("service") != service
            or os.path.normcase(str(value.get("workspace") or ""))
            != os.path.normcase(str(root.resolve()))
            or value.get("protected_tree_sha256")
            != _runtime_spec(root, service)["tree_sha256"]
            or value.get("command_sha256")
            != hashlib.sha256(expected_command.encode("utf-8")).hexdigest()
        ):
            return None
        managed = _ManagedProcess(
            pid=int(value.get("root_pid") or 0),
            creation_id=str(value.get("root_creation_id") or ""),
            popen=None,
            reattached=True,
        )
        if managed.pid < 1 or not managed.creation_id:
            return None
        _validate_managed_listener(root, service, managed)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    key = (str(root.resolve()).lower(), service)
    with _LOCK:
        _PROCESSES[key] = managed
        root_key = str(root.resolve()).lower()
        if root_key not in _ATEXIT_ROOTS:
            atexit.register(_stop_managed_services_at_exit, root.resolve())
            _ATEXIT_ROOTS.add(root_key)
    return managed


def _process_identity_alive(service: str, pid: int, creation_id: str) -> bool:
    try:
        facts = _runtime_snapshot(service, root_pid=pid).processes.get(pid)
    except (OSError, RuntimeError, ValueError):
        return False
    return facts is not None and facts.creation_id == creation_id


def _remove_service_identity(root: Path, service: str) -> None:
    path = _service_identity_path(root, service)
    if path.exists():
        if path_is_link_or_junction(path) or not path.is_file():
            raise RuntimeError(f"Managed {service} identity cannot be removed safely.")
        path.unlink()


def _terminate_process_tree(service: str, process: _ManagedProcess) -> None:
    if os.name != "nt":
        if process.popen is not None and process.popen.poll() is None:
            process.popen.terminate()
            try:
                process.popen.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.popen.kill()
                process.popen.wait(timeout=3)
        return
    taskkill = _windows_directory() / "System32" / "taskkill.exe"
    try:
        subprocess.run(
            [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=_sanitized_environment(),
        )
    except subprocess.TimeoutExpired:
        # Windows taskkill can outlive its timeout after it has already sent
        # termination to the exact verified tree. Poll the independently
        # recorded process identity below instead of turning a successful but
        # slow shutdown into a failed production task.
        pass
    # A loaded CUDA runner may take longer than taskkill itself to tear down.
    # Continue checking the exact PID plus immutable creation identity rather
    # than reporting failure while Windows is still completing that shutdown.
    # A fully loaded 20 GB H3 CUDA process on this 12 GB laptop took just over
    # thirty seconds to disappear after taskkill had already succeeded. Keep
    # the exact PID/creation-time guard, but allow Windows enough time to finish
    # releasing the driver-backed process before declaring shutdown unsafe.
    deadline = time.monotonic() + 55.0
    still_alive = True
    while time.monotonic() < deadline:
        # The immutable PID/creation identity is authoritative when available.
        # A Popen handle owned by a shutting-down parent can transiently report
        # `None` even after taskkill removed that exact OS process tree.
        still_alive = (
            _process_identity_alive(service, process.pid, process.creation_id)
            if process.creation_id
            else process.popen is not None and process.popen.poll() is None
        )
        if not still_alive:
            break
        time.sleep(0.2)
    if still_alive:
        raise RuntimeError("Workspace-managed local-engine process tree could not be stopped safely.")


def _wait_for_managed_json(
    root: Path,
    service_key: str,
    url: str,
    timeout: float,
    service: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _managed_process(root, service_key) is None:
            raise RuntimeError(f"Managed {service} exited before its loopback API became ready.")
        payload = _json_get(url, timeout=2.0)
        if payload is not None:
            managed = _managed_process(root, service_key)
            if managed is None:
                raise RuntimeError(f"Managed {service} exited during listener verification.")
            try:
                facts = _validate_managed_listener(root, service_key, managed)
            except Exception:
                # The root PID is the exact Popen created above, so terminating
                # its tree is safe even when a foreign process won the port race.
                if managed.popen is not None:
                    _terminate_process_tree(service_key, managed)
                with _LOCK:
                    _PROCESSES.pop((str(root.resolve()).lower(), service_key), None)
                raise
            managed.creation_id = facts.creation_id
            _write_service_identity(root, service_key, managed, facts)
            return payload
        time.sleep(0.5)
    raise RuntimeError(f"{service} did not become ready within {timeout:.0f} seconds.")


def _json_get(url: str, *, timeout: float) -> dict[str, Any] | None:
    try:
        with _LOOPBACK_OPENER.open(url, timeout=timeout) as response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                return None
            value = json.loads(raw.decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else {}


def _ollama_models() -> list[str]:
    payload = _json_get(f"{OLLAMA_URL}/api/tags", timeout=2.0)
    if not payload:
        return []
    values: list[str] = []
    for item in payload.get("models", []):
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("model") or "").strip()
            if name:
                values.append(name)
    return sorted(set(values))


def _file_payload(path: Path) -> dict[str, Any]:
    return {
        "filename": path.name,
        "present": path.is_file(),
        "bytes": path.stat().st_size if path.is_file() else 0,
        "path": str(path),
    }


def _require_verified_models(paths: dict[str, Path], label: str) -> None:
    missing = [path for path in paths.values() if not path.is_file()]
    if missing:
        raise RuntimeError(
            f"{label} model installation is incomplete: "
            + ", ".join(path.name for path in missing)
        )
    invalid = [
        path.name
        for path in paths.values()
        if not _verified_sha256(path, MODEL_SHA256[path.name])
    ]
    if invalid:
        raise RuntimeError(
            f"{label} model integrity verification failed: " + ", ".join(invalid)
        )


def _verified_sha256(path: Path, expected: str) -> bool:
    if path_is_link_or_junction(path) or not path.is_file():
        return False
    digest = _file_sha256(path)
    facts = path.stat()
    key = (str(path.resolve()).casefold(), facts.st_size, facts.st_mtime_ns, expected)
    with _LOCK:
        cached = _VERIFIED_FILES.get(key)
    if cached is not None:
        return cached
    valid = digest.casefold() == expected.casefold()
    with _LOCK:
        _VERIFIED_FILES[key] = valid
    return valid


def _file_sha256(path: Path) -> str:
    if path_is_link_or_junction(path) or not path.is_file():
        raise ValueError(f"Protected runtime files must be regular files: {path}")
    before = path.stat()
    key = (
        str(path.resolve()).casefold(),
        before.st_size,
        before.st_mtime_ns,
        int(getattr(before, "st_ino", 0)),
    )
    with _LOCK:
        cached = _FILE_DIGESTS.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(block)
    after = path.stat()
    if (
        after.st_size != before.st_size
        or after.st_mtime_ns != before.st_mtime_ns
        or int(getattr(after, "st_ino", 0)) != int(getattr(before, "st_ino", 0))
    ):
        raise RuntimeError(f"Protected runtime file changed while it was verified: {path}")
    value = digest.hexdigest()
    with _LOCK:
        _FILE_DIGESTS[key] = value
    return value


def _protected_tree_digest(
    root: Path, mutable_prefixes: tuple[str, ...]
) -> tuple[str, int]:
    """Hash every immutable publisher-bundle file and reject extra protected files."""

    root = Path(root)
    if path_is_link_or_junction(root) or not root.is_dir():
        raise RuntimeError(f"Verified runtime root is missing or is a reparse point: {root}")
    rows: list[tuple[str, Path, int]] = []
    pending: list[tuple[Path, str]] = [(root, "")]
    while pending:
        directory, prefix = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise RuntimeError(f"Could not inspect protected runtime directory: {directory}") from exc
        for entry in entries:
            path = Path(entry.path)
            relative = f"{prefix}{entry.name}".replace("\\", "/")
            if path_is_link_or_junction(path):
                raise RuntimeError(
                    f"Protected runtime trees cannot contain links or reparse points: {path}"
                )
            mutable = any(
                relative == value.rstrip("/") or relative.startswith(value)
                for value in mutable_prefixes
            )
            if entry.is_dir(follow_symlinks=False):
                if not mutable:
                    pending.append((path, f"{relative}/"))
                continue
            if not entry.is_file(follow_symlinks=False):
                raise RuntimeError(f"Protected runtime tree contains a non-file entry: {path}")
            if relative == ".mythoframe-runtime.json":
                continue
            if not mutable:
                rows.append((relative, path, entry.stat(follow_symlinks=False).st_size))
    rows.sort(key=lambda item: item[0])
    tree = hashlib.sha256()
    # The Comfy publisher bundle contains tens of thousands of small Python and
    # web files. Bounded parallel reads make a full trust-root check practical
    # while retaining a deterministic, path-sorted tree digest.
    with ThreadPoolExecutor(max_workers=min(16, max(1, os.cpu_count() or 1))) as pool:
        digests = list(pool.map(lambda item: _file_sha256(item[1]), rows))
    for (relative, _path, size), digest in zip(rows, digests):
        tree.update(f"{relative}\0{size}\0{digest}\n".encode("utf-8"))
    return tree.hexdigest(), len(rows)


def _require_runtime_manifest(workspace_root: Path, service: str) -> tuple[Path, dict[str, Any]]:
    try:
        spec = _runtime_spec(workspace_root, service)
    except KeyError as exc:  # pragma: no cover - private caller contract
        raise ValueError(f"Unknown local runtime: {service}")
    root = comfy_root(workspace_root) if service == "comfy" else ollama_root(workspace_root)
    manifest = confined_workspace_path(
        workspace_root,
        *root.relative_to(Path(workspace_root).resolve()).parts,
        ".mythoframe-runtime.json",
    )
    if not manifest.is_file() or path_is_link_or_junction(manifest):
        raise RuntimeError(
            f"The {service} runtime has no verified install manifest. See docs/local-studio.md."
        )
    try:
        raw = manifest.read_bytes()
        if len(raw) > 64 * 1024:
            raise RuntimeError(f"The {service} verified install manifest is too large.")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"The {service} verified install manifest is unreadable.") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 2
        or value.get("runtime") != service
        or str(value.get("source_archive_sha256") or "").casefold()
        != str(spec["archive_sha256"]).casefold()
        or str(value.get("protected_tree_sha256") or "").casefold()
        != str(spec["tree_sha256"]).casefold()
        or value.get("protected_file_count") != spec["file_count"]
    ):
        raise RuntimeError(f"The {service} verified install manifest does not match this build.")
    return root, spec


def _require_trusted_runtime(workspace_root: Path, service: str) -> None:
    root, spec = _require_runtime_manifest(workspace_root, service)
    digest, count = _protected_tree_digest(
        root, tuple(str(item) for item in spec["mutable_prefixes"])
    )
    if digest.casefold() != str(spec["tree_sha256"]).casefold() or count != spec["file_count"]:
        raise RuntimeError(
            f"The verified {service} runtime tree was changed after installation."
        )


def _ollama_model_files_present(
    workspace_root: Path, model: str = OLLAMA_MODEL
) -> bool:
    if model != OLLAMA_MODEL:
        return False
    try:
        manifest = _ollama_manifest_path(workspace_root, model)
        if (
            not manifest.is_file()
            or path_is_link_or_junction(manifest)
            or manifest.stat().st_size != OLLAMA_MODEL_MANIFEST_BYTES
            or not _verified_sha256(manifest, OLLAMA_MODEL_MANIFEST_SHA256)
        ):
            return False
        for digest, expected_bytes in OLLAMA_MODEL_BLOBS.items():
            blob = confined_workspace_path(
                workspace_root,
                ".tools",
                "ollama",
                "models",
                "blobs",
                f"sha256-{digest}",
            )
            if (
                not blob.is_file()
                or path_is_link_or_junction(blob)
                or blob.stat().st_size != expected_bytes
            ):
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _require_verified_ollama_model(
    workspace_root: Path, model: str = OLLAMA_MODEL
) -> None:
    if model != OLLAMA_MODEL:
        raise RuntimeError(f"Local planner model is not pinned by this build: {model}")
    manifest = _ollama_manifest_path(workspace_root, model)
    if (
        not manifest.is_file()
        or path_is_link_or_junction(manifest)
        or manifest.stat().st_size != OLLAMA_MODEL_MANIFEST_BYTES
        or not _verified_sha256(manifest, OLLAMA_MODEL_MANIFEST_SHA256)
    ):
        raise RuntimeError(
            f"Local planning model {model} manifest is missing, mutable, or untrusted. "
            "Choose Codex Luna, or explicitly reinstall the optional offline model "
            "before choosing the optional legacy planner."
        )
    try:
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Local planning model {model} manifest is unreadable.") from exc
    descriptors = [value.get("config", {})] + list(value.get("layers", []))
    observed = {
        str(item.get("digest") or "").removeprefix("sha256:")
        for item in descriptors
        if isinstance(item, dict)
    }
    if observed != set(OLLAMA_MODEL_BLOBS):
        raise RuntimeError(f"Local planning model {model} manifest references unpinned blobs.")
    for digest, expected_bytes in OLLAMA_MODEL_BLOBS.items():
        blob = confined_workspace_path(
            workspace_root,
            ".tools",
            "ollama",
            "models",
            "blobs",
            f"sha256-{digest}",
        )
        if (
            not blob.is_file()
            or path_is_link_or_junction(blob)
            or blob.stat().st_size != expected_bytes
            or not _verified_sha256(blob, digest)
        ):
            raise RuntimeError(
                f"Local planning model {model} blob failed integrity verification: {digest}"
            )


def _sanitized_environment() -> dict[str, str]:
    """Keep the runtime environment useful without forwarding app/cloud credentials."""

    secret_markers = (
        "KEY",
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "PASS",
        "CREDENTIAL",
        "AUTH",
        "BEARER",
        "COOKIE",
        "SESSION",
        "PRIVATE",
    )
    blocked_names = {
        "MYTHOFRAME_API_COMMAND",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    }
    environment = {
        name: value
        for name, value in os.environ.items()
        if not any(marker in name.upper() for marker in secret_markers)
        and name not in blocked_names
        and name.upper() not in blocked_names
    }
    environment.update(
        {
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "DO_NOT_TRACK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
    )
    return environment
