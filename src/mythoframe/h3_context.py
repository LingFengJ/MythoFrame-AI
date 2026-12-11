"""Explicit native H3 overlapping-window patch, never an edit/cut replacement."""
from __future__ import annotations

from copy import deepcopy
from typing import Any


def apply_context_windows(workflow: dict[str, Any], frame_count: int, settings: dict) -> dict:
    if not isinstance(settings, dict) or set(settings) - {"context_frames", "overlap_frames"}:
        raise ValueError("H3 context settings must specify only context_frames/overlap_frames.")
    length=settings.get("context_frames",124)
    overlap=settings.get("overlap_frames",39)
    if type(length) is not int or length<90 or length>260 or (length-5)%17:
        raise ValueError("H3 context length must be 17*n+5 frames between 90 and 260.")
    if type(overlap) is not int or overlap<22 or overlap>=length-17 or (overlap-5)%17:
        raise ValueError("H3 overlap must be aligned 17*n+5 and smaller than its window.")
    if type(frame_count) is not int or frame_count<=length or (frame_count-5)%17:
        raise ValueError("This short clip fits one context window; do not advertise a continuity benefit.")
    if "126" in workflow:
        raise ValueError("Context patch node is already present.")
    output=deepcopy(workflow)
    model=output["16"]["inputs"]["model"]
    if output["9"]["inputs"]["model"]!=model:
        raise ValueError("Guider and scheduler must share the same model patch chain.")
    output["126"]={"class_type":"MiniMaxH3ContextWindows","inputs":{
        "model":model,"context_length":length,"context_overlap":overlap,
        "fuse_method":"pyramid","freenoise":True,"split_conds_to_windows":False}}
    output["16"]["inputs"]["model"]=["126",0]
    output["9"]["inputs"]["model"]=["126",0]
    return output
