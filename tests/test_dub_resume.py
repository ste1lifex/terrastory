"""配音任务规划、索引与取消后的续跑。用测试音验证 WAV，不导入推理库。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import soundfile as sf

from terrastory import audio_compat, gen_chapter as gen, library


class ResumeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(__file__).resolve().parent / "_artifacts"
        root.mkdir(exist_ok=True)
        self.dest = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root)))
        self.idx = self.dest / "index.json"
        stack.enter_context(patch.dict(sys.modules, torch=SimpleNamespace()))
        stack.enter_context(patch.object(audio_compat, "install"))
        stack.enter_context(patch.object(library, "_voice_id_set", return_value={"A", "B", "C"}))
        stack.enter_context(patch.object(library, "build_cast", side_effect=self.cast))
        stack.enter_context(patch.object(gen.VoiceBank, "get", side_effect=lambda vid: vid))
        fake = SimpleNamespace(DEVICE="cpu"), SimpleNamespace(set_seed=lambda _: None)
        self.load = stack.enter_context(patch.object(gen, "load_glm", return_value=(*fake, None, None, None, None)))
        self.tone = np.sin(np.arange(6000) * 0.1).astype("float32") * 0.15
        self.synth = stack.enter_context(patch.object(gen, "synth", return_value=self.tone))

    def cast(self, *_):
        return dict(items=[dict(key=str(i), i=i, speaker=sp, voice="A", text="测试")
                           for i, sp in enumerate(["", "角色", "", "角色", "第三人"])],
                    voices=["A"], title="测试", chapter="第一章", chars=10)

    def generate(self, *options, mapping=None):
        args = ["gen_chapter", "--scene-id", "test", "--out", str(self.dest), *options]
        if mapping:
            p = self.dest / "map.json"
            p.write_text(json.dumps(mapping), encoding="utf-8")
            args.extend(["--cast-file", str(p)])
        with patch.object(sys, "argv", args):
            gen.main()
        return json.loads(self.idx.read_bytes())["items"]

    def test_limit_counts_only_pending(self):
        self.assertEqual([r["key"] for r in self.generate("--limit", "2")], ["0", "1"])
        self.assertEqual(len(self.generate("--limit", "2")), 4)
        self.assertEqual(len(self.generate("--limit", "2")), 5)
        self.assertEqual(len(self.generate("--limit", "2")), 5)
        self.assertEqual(self.synth.call_count, 5)
        self.assertEqual(self.load.call_count, 3)

    def test_narration_matches_old_and_new_without_touching_named_npc(self):
        self.generate("--limit", "2")
        rows = self.generate("--only-speakers", "旁白", mapping={"旁白": "B"})
        self.assertEqual([r["voice"] for r in rows], ["B", "A", "B"])
        self.assertEqual(self.synth.call_count, 4)

    def test_select_then_limit(self):
        rows = self.generate("--only-speakers", "第三人", "--limit", "1")
        self.assertEqual([r["key"] for r in rows], ["4"])
        self.assertEqual(len(json.loads(self.idx.read_bytes())["expectedKeys"]), 5)

    def test_bad_target_is_not_success(self):
        with self.assertRaisesRegex(SystemExit, "没有匹配"):
            self.generate("--only-speakers", "不存在")
        self.load.assert_not_called()

    def test_broken_file_respects_override(self):
        self.generate("--limit", "1", mapping={"旁白": "B"})
        for mapping, expected in ((None, "B"), ({"旁白": "C"}, "C")):
            sf.write(str(self.dest / "0.wav"), np.zeros(6000), 24000)
            rows = self.generate("--limit", "1", mapping=mapping)
            self.assertEqual(rows[0]["voice"], expected)

    def test_recast_then_cancel_after_one(self):
        self.generate()
        self.synth.side_effect = [self.tone, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.generate("--only-speakers", "旁白", mapping={"旁白": "B"})
        rows = json.loads(self.idx.read_bytes())["items"]
        self.assertEqual([r["voice"] for r in rows], ["B", "A", "A", "A", "A"])

    def test_failed_replacement_keeps_audio(self):
        original = self.generate("--limit", "1")
        audio = (self.dest / "0.wav").read_bytes()
        self.synth.side_effect = RuntimeError("推理异常")
        with self.assertRaisesRegex(SystemExit, "合成失败"):
            self.generate("--force", "--limit", "1", mapping={"旁白": "C"})
        self.assertEqual((self.dest / "0.wav").read_bytes(), audio)
        self.assertEqual(json.loads(self.idx.read_bytes())["items"], original)
