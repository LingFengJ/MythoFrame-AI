import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from mythoframe import local_setup, local_runtime


class RegisterRuntimeTests(TestCase):
    def test_registers_pinned_runtime_only(self):
        profile = local_setup.DEFAULT_PROFILE
        pin = local_setup.PROFILES[profile]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            portable = local_runtime.comfy_profile_root(root, profile)
            for path in ("ComfyUI/main.py", "python_embeded/python.exe"):
                file = portable / path
                file.parent.mkdir(parents=True)
                file.touch()
            marker = root / ".mythoframe/runtime-profile.json"
            with patch.object(local_setup, "_require_idle"), patch.object(
                local_setup, "_protected_tree_digest", return_value=("changed", pin["file_count"])
            ):
                with self.assertRaisesRegex(RuntimeError, "pinned tree"):
                    local_setup.register_comfy(root, profile)
            self.assertFalse(marker.exists())
            self.assertFalse((portable / ".mythoframe-runtime.json").exists())
            with patch.object(local_setup, "_require_idle"), patch.object(
                local_setup, "_protected_tree_digest", return_value=(pin["tree_sha256"], pin["file_count"])
            ):
                self.assertEqual(local_setup.register_comfy(root, profile), portable)
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["profile"], profile)
            self.assertEqual(local_runtime._require_runtime_manifest(root, "comfy")[0], portable)
