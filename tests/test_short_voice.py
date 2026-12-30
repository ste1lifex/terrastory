"""短句重试与桌面演出重建。使用合成测试信号，不调用模型。"""
from __future__ import annotations

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from desktop.tools import build_sim_host
from terrastory.voice_quality import generate_checked


RATE = 24000
TONE = (.2 * np.sin(np.arange(4800) / 10)).astype(np.float32)
EMPTY_CAT = "torch.cat(): expected a non-empty list of Tensors"


class ShortVoiceTests(unittest.TestCase):
    def test_single_character_and_punctuation_preserved(self):
        for text in ("嗯", "好！", "啊？"):
            with self.subTest(text=text):
                render = Mock(side_effect=[np.empty(0), TONE])
                out = generate_checked(render, text, 6, RATE)
                np.testing.assert_array_equal(out, TONE)
                self.assertEqual([c.args[0] for c in render.call_args_list], [text, text])
                self.assertNotEqual(*[c.args[1] for c in render.call_args_list])

    def test_short_output_errors_before_waveform(self):
        for error in (
            RuntimeError(EMPTY_CAT),
            RuntimeError("stack expects a non-empty TensorList"),
            ValueError("need at least one array to concatenate"),
            ValueError("Empty audio"),
            RuntimeError("Argument #4: Padding size should be less than the corresponding input dimension"),
            RuntimeError("Calculated padded input size per channel: (2). Kernel size: (3). "
                         "Kernel size can't be greater than actual input size"),
        ):
            with self.subTest(error=error):
                render = Mock(side_effect=[error, TONE])
                np.testing.assert_array_equal(generate_checked(render, "嗯？", 6, RATE), TONE)
                self.assertEqual(render.call_count, 2)

    def test_error_and_silence_share_retry_limit_and_keep_one_take(self):
        pair = np.r_[TONE, np.zeros(RATE // 4), -TONE]
        render = Mock(side_effect=[RuntimeError(EMPTY_CAT), np.zeros_like(TONE),
                                   np.empty(0), ValueError("empty waveform"), pair])
        out = generate_checked(render, "好！", 7, RATE)
        np.testing.assert_array_equal(out[:len(TONE)], TONE)
        self.assertFalse(out[len(TONE):].any())
        calls = render.call_args_list
        self.assertEqual([c.args[0] for c in calls],
                         ["好！", "好！", "……好！……", "……好！……", "好！……好！"])
        self.assertEqual(len({c.args[1] for c in calls}), 5)

    def test_failed_fallback_stops(self):
        render = Mock(side_effect=RuntimeError(EMPTY_CAT))
        with self.assertRaisesRegex(RuntimeError, "non-empty"):
            generate_checked(render, "好", 8, RATE)
        self.assertEqual(render.call_count, 5)

    def test_unrelated_errors_are_never_retried(self):
        for error in (
            RuntimeError("CUDA out of memory"),
            RuntimeError("CUDA error: device-side assert triggered"),
            ValueError("prompt_token_list cannot be empty."),
            ValueError("Unsupported sample_rate: 24000"),
            FileNotFoundError("campplus.onnx"),
            MemoryError(),
        ):
            with self.subTest(error=error):
                render = Mock(side_effect=error)
                with self.assertRaises(type(error)) as caught:
                    generate_checked(render, "嗯。", 9, RATE)
                self.assertIs(caught.exception, error)
                render.assert_called_once_with("嗯。", 9)

    def test_long_line_never_uses_short_fallback(self):
        line = "这是一句完整的长对白。"
        render = Mock(side_effect=RuntimeError(EMPTY_CAT))
        with self.assertRaises(RuntimeError):
            generate_checked(render, line, 5, RATE)
        render.assert_called_once_with(line, 5)
        silent = Mock(return_value=np.empty(0))
        with self.assertRaises(ValueError):
            generate_checked(silent, line, 5, RATE)
        self.assertEqual(silent.call_count, 4)


class VoiceHostTests(unittest.TestCase):
    def test_host_rebuild_keeps_desktop_matcher(self):
        artifacts = Path(__file__).parent / "_artifacts"
        artifacts.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=artifacts)))
        oss, out = root / "oss", root / "web" / "sim"
        oss.mkdir()
        out.mkdir(parents=True)
        raw = oss / "Widget_ScenarioSimulator.raw"
        raw.write_text("<includeonly>" + " " * 1024 + "</includeonly>", encoding="utf-8")
        (oss / "sim-voice.js").write_text("var MIN_CHARS_FINAL = 2;", encoding="utf-8")
        (oss / "sim-voice-selftest.js").write_text("", encoding="utf-8")
        ui = root / "sim-ui.js"
        ui.write_text("", encoding="utf-8")
        matcher = out / "sim-voice.js"
        source = (build_sim_host.OUT / matcher.name).read_bytes()
        self.enterContext(patch.multiple(build_sim_host, ROOT=root, OUT=out, OSS=oss,
                                         RAW_CANDIDATES=[raw], UI_SRC=ui))
        self.enterContext(patch.object(sys, "argv", ["build_sim_host.py"]))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        with self.assertRaisesRegex(SystemExit, "sim-voice.js"):
            build_sim_host.main()
        matcher.write_bytes(source)
        build_sim_host.main()
        self.assertEqual(matcher.read_bytes(), source)
        self.assertIn("loadScript('sim-voice.js')", (out / "host.html").read_text("utf-8"))
