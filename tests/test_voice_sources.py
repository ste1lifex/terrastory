"""参考音色下载与修复。临时目录、内存 WAV，禁止访问真实网络或模型。"""
import io
import json
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pipeline import build_name_map as names, fetch_reserved_voices as refs, fetch_voices as ops
from terrastory import config, setup


def audio(sample=b"\x12\x00"):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", "NONE"))
        w.writeframes(sample * 12000)
    return stream.getvalue()


WAV = audio()
TXT = "参考语音。".encode()
CHAR_ID = "char_999_test"
WORDS = {"a": {"charId": CHAR_ID, "voiceAsset": CHAR_ID + "/CN_001",
               "voiceTitle": "交谈1", "voiceText": "这是一句足够长的示例文本。"}}
TABLE = json.dumps({"charWords": WORDS}).encode()


class VoiceSources(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.voices = self.root / "voices"
        self.voices.mkdir()
        self.enterContext(patch.multiple(config, VOICES=self.voices, MEDIA=self.root / "media",
                                         LIBRARY=self.root / "library"))
        self.enterContext(patch.multiple(ops, ROOT=str(self.root), CACHE_DIR=str(self.root / "cache")))
        self.enterContext(patch.object(refs, "SEED_DIR", self.root / "seed"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.http = self.enterContext(patch("urllib.request.urlopen", side_effect=OSError("offline")))

    def test_fallback_and_offline_reuse(self):
        self.http.side_effect = [TimeoutError(), io.BytesIO(TABLE)]
        self.assertEqual(ops.load_table(), WORDS)
        self.assertIn("cdn.jsdelivr.net/gh/Kengxxiao", self.http.call_args.args[0].full_url)
        self.assertTrue(ops.build_candidates(list(WORDS.values())))
        self.assertEqual(ops.load_table(), WORDS)
        self.assertEqual(self.http.call_count, 2)

    def test_invalid_cache_and_mirrors(self):
        path = Path(ops.CACHE_DIR) / "charword_table.json"
        path.parent.mkdir()
        path.write_bytes(b'{"charWords": {}}')
        unsafe = TABLE.replace(CHAR_ID.encode(), b"../outside")
        self.http.side_effect = [io.BytesIO(data) for data in (unsafe, b'{"message":"error"}',
                                                              b"<html>", TABLE)]
        self.assertEqual(ops.load_table(), WORDS)
        self.assertEqual(path.read_bytes(), TABLE)

    def test_all_failed_and_legacy_cache(self):
        with self.assertRaises(RuntimeError):
            ops.load_table()
        self.assertFalse((Path(ops.CACHE_DIR) / "charword_table.json").exists())
        (self.root / "cw.json").write_bytes(TABLE)
        self.http.reset_mock()
        self.assertEqual(ops.load_table(), WORDS)
        self.http.assert_not_called()

    def test_character_table_fallback(self):
        body = json.dumps({CHAR_ID: {"name": "测试"}}).encode()
        self.http.side_effect = [io.BytesIO(b'{"char_1": null}'),
                                 io.BytesIO(b'{"char_1":{"name":" "}}'), io.BytesIO(body)]
        self.assertEqual(names.table_names(), {"测试": CHAR_ID})
        self.assertEqual(names.table_names(), {"测试": CHAR_ID})
        self.assertEqual(self.http.call_count, 3)

    def test_keep_offline_table_name(self):
        dst = self.voices / "name_map.json"
        dst.write_text(json.dumps({"旧名": {"charId": CHAR_ID, "source": "table"}}), "utf-8")
        (self.voices / (CHAR_ID + ".wav")).write_bytes(WAV)
        names.main()
        self.assertEqual(json.loads(dst.read_bytes())["旧名"]["charId"], CHAR_ID)

    def test_corruption_blocks_ready_and_can_be_repaired(self):
        refs.SEED_DIR.mkdir()
        for vid in refs.VOICE_IDS:
            (refs.SEED_DIR / (vid + ".wav")).write_bytes(WAV)
            (refs.SEED_DIR / (vid + ".txt")).write_bytes(TXT)
        for i in range(7):
            (self.voices / f"char_{i}.wav").write_bytes(WAV)
        (self.voices / "name_map.json").write_bytes(b"{}")
        self.assertEqual(refs.main([]), 0)
        self.assertTrue(setup.voices_ready())
        for suffix, data in (("wav", WAV[:-300]), ("wav", audio(b"\0\0")),
                             ("wav", WAV[:16] + b"\xff" * 4 + WAV[20:]),
                             ("wav", b"RIFF" + bytes(14000)), ("txt", b"\xff"),
                             ("txt", b"  \n"), ("txt", b"<html>denied</html>")):
            with self.subTest(suffix=suffix, size=len(data)):
                (self.voices / f"end_admin_m.{suffix}").write_bytes(data)
                self.assertFalse(setup.voices_ready())
                self.assertEqual(refs.main(["--check"]), 2)
                self.assertEqual(refs.main([]), 0)
                self.assertTrue(setup.voices_ready())
        self.http.assert_not_called()

    def test_ref_mirror_rejects_broken_pair(self):
        self.http.side_effect = [io.BytesIO(data) for data in (WAV, b"Not Found", WAV, TXT)]
        ok, _ = refs.from_net(self.voices, "_npc", (refs.PUBLIC_BASE,) + refs.MIRROR_BASES, 1)
        self.assertTrue(ok and refs.valid_pair(self.voices, "_npc"))
        self.assertIn("cdn.jsdelivr.net", self.http.call_args.args[0].full_url)
        self.http.side_effect = [io.BytesIO(audio(b"\x13\0")), io.BytesIO(b"\xff")]
        ok, _ = refs.from_net(self.voices, "_npc", (refs.PUBLIC_BASE,), 1)
        self.assertFalse(ok)
        self.assertEqual((self.voices / "_npc.wav").read_bytes(), WAV)
        self.assertEqual((self.voices / "_npc.txt").read_bytes(), TXT)
