"""Pinned, tested Comfy0.41 profile; not a self-approved runtime manifest.

Snapshot from the SHA256-verified official0.41 NVIDIA portable bundle, plus
the three pinned LightVAE files and the inspected MythoFrame trial helper.
Production starts with all custom nodes disabled; native H3 and FLUX3 only.
"""

COMFY041_SPEC = {
    "archive_sha256": "7ff446d6904a9eecdfa07870a06238cc33a6204dcd31726edc6783efd080ac34",
    "tree_sha256": "ab94cff3757563ece16b2d989ef1c2153b9cd566ef6a571f86d2785a5bc8afcd",
    "file_count": 62512,
    "mutable_prefixes": (
        "ComfyUI/models/", "ComfyUI/input/", "ComfyUI/output/", "ComfyUI/temp/", "ComfyUI/user/",
        "ComfyUI/tests/__pycache__/",
    ),
}
