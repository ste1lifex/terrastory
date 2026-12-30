"""无需 GPU、模型或网络的 GLM 安装检查。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline import fetch_model as model  # noqa: E402


class GlmFilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.weights = self.home / "weights/glm_tts"
        self.code = self.home / "code_glm"
        self.ckpt = self.code / "ckpt"
        self.enterContext(patch.object(model, "MIN_BYTES", {k: 4 for k in model.MIN_BYTES}))
        self.enterContext(patch.object(model, "log"))
        self.enterContext(patch.object(model, "emit"))
        self.enterContext(patch.object(model.urllib.request, "urlopen",
                                       side_effect=AssertionError("禁止访问网络")))
        for root, files in [(self.weights, model.WEIGHT_KEYS), (self.code, model.CODE_KEYS)]:
            for rel in files:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"test")

    def test_missing_model_file(self):
        self.assertTrue(model.weights_ready(self.weights))
        for name in ("hift/hift.pt", "llm/config.json", "speech_tokenizer/config.json",
                     "speech_tokenizer/preprocessor_config.json",
                     "vq32k-phoneme-tokenizer/tokenization_chatglm.py",
                     "vq32k-phoneme-tokenizer/tokenizer_config.json"):
            with self.subTest(name=name):
                p = self.weights / name
                p.rename(p.with_suffix(".part"))
                self.assertFalse(model.weights_ready(self.weights))
                p.write_bytes(b"test")

    def test_truncated_file(self):
        (self.weights / "flow/flow.pt").write_bytes(b"x")
        (self.weights / "junk.part").write_bytes(b"x" * 1000)
        self.assertFalse(model.weights_ready(self.weights))

    def test_missing_code(self):
        self.assertTrue(model.code_files_ok(self.code))
        for name in ("utils/yaml_util.py", "frontend/campplus.onnx", "cosyvoice/cli/frontend.py",
                     "utils/whisper_models/modeling_whisper.py", "flow/dit.py", "llm/glmtts.py"):
            with self.subTest(name=name):
                p = self.code / name
                p.write_bytes(b"")
                self.assertFalse(model.code_files_ok(self.code))
                p.write_bytes(b"test")

    def test_healthy_link_is_reused(self):
        self.assertTrue(model.ensure_ckpt(self.code, self.weights))
        self.assertTrue(model.code_ready(self.code))
        self.assertTrue(model.ensure_ckpt(self.code, self.weights))
        self.assertEqual(model.do_check(self.home), 0)

    def test_ckpt_directory_never_replaced(self):
        self.ckpt.mkdir()
        note = self.ckpt / "note"
        note.write_bytes(b"mine")
        self.assertFalse(model.code_ready(self.code))
        self.assertFalse(model.ensure_ckpt(self.code, self.weights))
        self.assertEqual(model.main(["--home", str(self.home)]), 1)
        self.assertEqual(note.read_bytes(), b"mine")

    def test_wrong_then_broken_link(self):
        other = self.home / "other"
        other.mkdir()
        self.assertTrue(model.ensure_ckpt(self.code, other))
        self.assertFalse(model.code_ready(self.code))
        self.assertFalse(model.ensure_ckpt(self.code, self.weights))
        self.assertTrue(self.ckpt.samefile(other))
        other.rename(self.home / "moved")
        self.assertFalse(model.code_ready(self.code))
        self.assertFalse(model.ensure_ckpt(self.code, self.weights))
        self.assertTrue(os.path.lexists(self.ckpt))

    def test_invalid_zip_preserves_code(self):
        def download(path, _):
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("repo/glmtts_inference.py", b"broken")
        with patch.object(model, "_download_code_zip", download), self.assertRaises(OSError):
            model.install_code(self.home, model.Limiter(0), force=True)
        self.assertEqual((self.code / "glmtts_inference.py").read_bytes(), b"test")

    def test_code_replacement_keeps_backup(self):
        def download(path, _):
            with zipfile.ZipFile(path, "w") as z:
                for k in model.CODE_KEYS:
                    z.writestr("repo/" + k, b"updated")
        with patch.object(model, "_download_code_zip", download):
            model.install_code(self.home, model.Limiter(0), force=True)
        previous, = self.home.glob("code_glm_old_*")
        self.assertEqual((previous / "glmtts_inference.py").read_bytes(), b"test")
        self.assertEqual((self.code / "glmtts_inference.py").read_bytes(), b"updated")


if __name__ == "__main__":
    unittest.main()
