"""Official 0.44 portable profile, pristine publisher archive fingerprint.

Calculated immediately after SHA256-verified extraction, before executing its
interpreter or adding any code. Custom nodes remain disabled in production.
"""
COMFY044_SPEC = {
    "archive_sha256": "7170c2db49c182a81adcc051e80234f99dd891656fb200737f87797876348f96",
    "tree_sha256": "313f3226c6b7b99975aa8cec8dfcf5a8039a4ba85da945ee8d558e1b8bd6ad55",
    "file_count": 62579,
    "mutable_prefixes": (
        "ComfyUI/models/", "ComfyUI/input/", "ComfyUI/output/", "ComfyUI/temp/", "ComfyUI/user/",
        "ComfyUI/tests/__pycache__/",
    ),
}
