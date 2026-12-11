"""Native local finishing graphs; no cloud nodes or audio regeneration.

These operate on a single shot, never across an editorial cut. Raw inputs and
the selected finishing recipe remain durable, separate artifacts.
"""
from __future__ import annotations

from copy import deepcopy
import math
from mythoframe.local_runtime import UPSCALE_MODELS, RELAY_VAE


def apply_relay_x2(baseline: dict) -> dict:
    graph = deepcopy(baseline)
    graph.update({
        "93": {"class_type": "UNETLoader", "inputs": {
            "unet_name": UPSCALE_MODELS["relay_x2"], "weight_dtype": "default"}},
        "94": {"class_type": "RelayVSRConditioning", "inputs": {
            "model": ["93", 0], "images": ["81", 0]}},
        "96": {"class_type": "KSampler", "inputs": {
            "model": ["93", 0], "positive": ["94", 0], "negative": ["94", 0],
            "latent_image": ["94", 1], "seed": 42, "steps": 1, "cfg": 1.0,
            "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "97": {"class_type": "VAELoader", "inputs": {"vae_name": RELAY_VAE}},
        "98": {"class_type": "VSRDecode", "inputs": {
            "vae": ["97", 0], "samples": ["96", 0], "images": ["81", 0], "detail": 1.0}},
    })
    graph["95"]["inputs"]["image"] = ["98", 0]
    return graph


def upscale_label(model: str) -> str:
    return "RelayVSR x2 时序超分" if model == UPSCALE_MODELS["relay_x2"] else "RealESRGAN x2 逐帧超分"


RAFT_MODEL = "raft_large_C_T_SKHT_V2-ff5fadd5.pth"


def apply_deflicker(baseline: dict, *, strength: float = 0.35) -> dict:
    """Conservative per-shot filtering, guided by the untouched source motion."""
    if isinstance(strength, bool) or not isinstance(strength, (int, float)) or not math.isfinite(strength) or not 0 < strength <= 1:
        raise ValueError("Deflicker strength must be a finite number between 0 and 1")
    graph = deepcopy(baseline)
    if graph.get("91", {}).get("inputs", {}).get("images") != ["95", 0]:
        raise ValueError("Deflicker requires the bounded single-shot finishing graph")
    graph["100"] = {"class_type": "OpticalFlowLoader", "inputs": {"model_name": RAFT_MODEL}}
    graph["101"] = {"class_type": "VideoDeflicker", "inputs": {
        "optical_flow": ["100", 0], "images": ["95", 0], "guide": ["81", 0],
        "strength": float(strength), "direction": "bidirectional", "threshold": 0.1}}
    graph["91"]["inputs"]["images"] = ["101", 0]
    return graph
