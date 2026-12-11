"""Register an already extracted, publisher-pinned ComfyUI portable runtime."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket

from mythoframe.jobs import JobStore
from mythoframe.local_runtime import COMFY_HOST, COMFY_PORT, _protected_tree_digest, comfy_profile_root, confined_workspace_path
from mythoframe.runtime047 import COMFY047_SPEC
from mythoframe.runtime048 import COMFY048_SPEC
from mythoframe.storage import atomic_write_text

PROFILES = {"comfy047_local": COMFY047_SPEC, "comfy048_local": COMFY048_SPEC}
DEFAULT_PROFILE = "comfy048_local"


def _require_idle(root: Path) -> None:
    with socket.socket() as connection:
        connection.settimeout(0.5)
        if connection.connect_ex((COMFY_HOST, COMFY_PORT)) == 0:
            raise RuntimeError("Stop the existing ComfyUI process before registering a runtime.")
    if JobStore(root).list_jobs(states=("queued", "running", "collecting"), limit=1):
        raise RuntimeError("Finish active jobs before changing the runtime profile.")


def register_comfy(root: Path, profile: str) -> Path:
    if profile not in PROFILES:
        raise ValueError("Unsupported portable runtime profile.")
    root = root.resolve()
    _require_idle(root)
    portable = comfy_profile_root(root, profile)
    spec = PROFILES[profile]
    if not (portable / "python_embeded/python.exe").is_file() or not (portable / "ComfyUI/main.py").is_file():
        raise FileNotFoundError(f"Extract the official portable build into {portable} first.")
    digest, count = _protected_tree_digest(portable, spec["mutable_prefixes"])
    if (digest, count) != (spec["tree_sha256"], spec["file_count"]):
        raise RuntimeError("The extracted runtime does not match the publisher-pinned tree.")
    _require_idle(root)
    manifest = confined_workspace_path(root, *portable.relative_to(root).parts, ".mythoframe-runtime.json")
    profile_file = confined_workspace_path(root, ".mythoframe", "runtime-profile.json")
    atomic_write_text(manifest, json.dumps({
        "schema_version": 2, "runtime": "comfy", "source_archive_sha256": spec["archive_sha256"],
        "protected_tree_sha256": digest, "protected_file_count": count,
    }, indent=2) + "\n")
    atomic_write_text(profile_file, json.dumps({"schema_version": 1, "profile": profile}, indent=2) + "\n")
    return portable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--profile", choices=tuple(PROFILES), default=DEFAULT_PROFILE)
    args = parser.parse_args()
    try:
        portable = register_comfy(args.root, args.profile)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"Runtime not registered: {exc}\n")
    print(f"Registered {args.profile}: {portable}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
