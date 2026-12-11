"""Official 0.47 portable, fingerprinted before its first execution.

Source archive hash is publisher-pinned. Activation additionally requires real
local regression receipts; this module alone does not select the runtime.
"""
from mythoframe.runtime044 import COMFY044_SPEC

COMFY047_SPEC = {
    "archive_sha256": "8ab3f3f22161689436befe60fcc127a306577ab4eec3b524d0ef6ecd1aed8153",
    "tree_sha256": "009b1a74eba097e77db69e1b4aa9b3d23f7bb942df8cf4443068bb8a35f0b6ed",
    "file_count": 64622,
    "mutable_prefixes": COMFY044_SPEC["mutable_prefixes"],
}
