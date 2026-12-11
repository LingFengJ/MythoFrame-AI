"""Explicit, offline skill loading for the tool-disabled directing process."""
from __future__ import annotations

import hashlib
from importlib.resources import files


STORYBOARD_SKILL = "mythoframe-storyboard"


def load_director_skill(name: str) -> tuple[str, dict[str, str]]:
    # Never accept a source-supplied path or fetch mutable remote instructions.
    if name != STORYBOARD_SKILL:
        raise ValueError(f"Unknown director skill: {name}")
    raw = files("mythoframe").joinpath("skills", name, "SKILL.md").read_bytes()
    text = raw.decode("utf-8")
    if not text.startswith("---\n") or len(raw) > 16000:
        raise ValueError("Invalid or unexpectedly large bundled director skill")
    return text, {"name": name, "sha256": hashlib.sha256(raw).hexdigest(),
                  "loading": "explicit_prompt_injection", "version": "2026-12-09"}
