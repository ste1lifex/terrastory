"""备用源离线回归。脚本和分支内容均为测试数据，不访问素材库。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

from pipeline import fetch_library, story_fallback as fallback
from terrastory import library


ROW = {"id": "ak_activities_sample_level_sample_st01", "availableLanguages": ["zh", "en"]}
SCRIPT = """[HEADER(key="test")]
[Background(image="bg_test")]
[Sticker(id="title", text="标题")]
[charslot(slot="left",name="avg_npc_100")]
[name="甲"]出发。
[Decision(options="左边;右边",values="1;2")]
[Predicate(references="1")]
[multiline(name="乙")]左。
[Predicate(references="2")]
[Subtitle(text="右。")]
[Predicate(references="1;2")]
[PlayMusic(key="$sample_loop")]
[Image(image="cg_test")]
风停了。
"""


def _response(raw, content="text/plain"):
    response = requests.Response()
    response.status_code = 200
    response._content = raw
    response._content_consumed = True
    response.url = "https://example.test/script.txt"
    response.headers["Content-Type"] = content
    return response


class StoryFallbackTests(unittest.TestCase):
    def test_known_paths_and_old_catalog_layouts(self):
        samples = (
            "activities/sample/level_sample_st01",
            "obt/main/level_main_01-02_beg",
            "obt/memory/story_sample_1_1",
            "obt/guide/beg/0_welcome_to_guide",
            "obt/roguelike/ro1/level_rogue1_entry",
            "activities/act19side/level/act19side_sub-1-1",
        )
        for path in samples:
            row = {"id": "ak_" + path.replace("/", "_")}
            self.assertEqual(fallback.asset_for(row), path)
            self.assertEqual(fallback.asset_for({**row, "scriptAsset": path + ".txt"}), path)

    @patch.object(requests, "get")
    def test_invalid_paths_do_not_request(self, get):
        for row in ({"id": "profile_no_script"}, {"id": "ak_obt_main_CON"},
                    {**ROW, "scriptAsset": "activities/other/level_sample_st01"},
                    {**ROW, "scriptAsset": "../../test"}, {**ROW, "scriptAsset": "https://example.test"}):
            with self.assertRaises(ValueError):
                fallback.load_script(row)
        get.assert_not_called()

    @patch.object(requests, "get")
    def test_retry_other_sources_and_validate_before_accepting(self, get):
        get.side_effect = [
            requests.Timeout("network"),
            _response(b"<html>busy</html>", "text/html"),
            _response(b'[HEADER(key="bad")]\n[Blocker]'),
            _response(SCRIPT.encode("utf-8-sig")),
        ]
        self.assertEqual(fallback.load_script(ROW), SCRIPT)
        self.assertEqual(get.call_count, 4)
        for args, kwargs in get.call_args_list:
            self.assertTrue(args[0].startswith("https://"))
            self.assertTrue(args[0].endswith("/activities/sample/level_sample_st01.txt"))
            self.assertTrue(kwargs.get("verify", True))
            self.assertIs(kwargs["allow_redirects"], False)
            self.assertIn("timeout", kwargs)

    @patch.object(requests, "get")
    def test_incomplete_response_skipped(self, get):
        partial = _response(SCRIPT.encode())
        partial.status_code = 206
        oversized = _response(SCRIPT.encode())
        oversized.headers["Content-Length"] = str(fallback._MAX_SCRIPT + 1)
        get.side_effect = [partial, oversized, _response(SCRIPT.encode())]
        self.assertEqual(fallback.load_script(ROW), SCRIPT)
        self.assertEqual(get.call_count, 3)

    @patch.object(requests, "get")
    def test_reject_invalid_responses(self, get):
        get.side_effect = [_response(body) for body in (
            b"{}", b"not a story", b"[HEADER()]\n<script>bad</script>", b"\xff")]
        with self.assertRaisesRegex(OSError, "备用源"):
            fallback.fetch_record(ROW)

    def test_body_preserves_source_and_choice_targets(self):
        result = fallback.fetch_record(ROW, SCRIPT)
        self.assertEqual(result["sourceProvider"], "gamedata")
        self.assertEqual(result["availableLanguages"], ["zh"])
        self.assertEqual(ROW["availableLanguages"], ["zh", "en"])
        lines = result["lines"]
        self.assertEqual([row["zh"] for row in lines], ["标题", "出发。", "", "左。", "右。", "风停了。"])
        self.assertEqual(lines[1]["spk_zh"], "甲")
        self.assertNotIn("en", lines[1])
        self.assertEqual(lines[1]["source"]["sourceIndex"], 4)
        self.assertEqual([op["target"] for op in lines[2]["options"]], [line["nodeId"] for line in lines[3:5]])
        self.assertEqual(result["entryNodeId"], lines[0]["nodeId"])
        self.assertEqual(len({line["id"] for line in lines}), len(lines))
        self.assertEqual(fetch_library._record(ROW["id"], result, 1)["script"], fallback.asset_for(ROW))

    def test_media_reuses_local_line_ids_translations_and_music(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fallback.config, "DATA", Path(tmp)):
            assets = Path(tmp) / "assets"
            assets.mkdir()
            manifest = {"assets": {"audio/music/sample_loop.mp3": {"key": "$sample_loop"}}}
            (assets / "manifest.json").write_text(json.dumps(manifest), "utf8")
            body = fallback.fetch_record(ROW, SCRIPT)
            body["lines"][1].update(id="preserved", en="Go")
            media = fallback.build_media(ROW, SCRIPT, body)
            lines = media["graph"]["lines"]
            texts = [l for l in lines if l["type"] != "media"]
            self.assertEqual(texts[1]["id"], "preserved")
            self.assertEqual(texts[1]["en"], "Go")
            self.assertEqual(texts[1]["speakerArt"], "avg_npc_100")
            self.assertNotIn("speakerArt", body["lines"][1])
            cues = [l["media"] for l in lines if l["type"] == "media"]
            self.assertIn("assets/audio/music/sample_loop.mp3", [cue.get("loop") for cue in cues])
            self.assertIn("assets/avg/images/cg_test.png", [cue.get("resource") for cue in cues])
            with patch.object(library, "scene", return_value=body), patch.object(library, "media", return_value=media):
                merged = library.playback_lines(ROW["id"])
            self.assertEqual([l["id"] for l in merged if l["type"] != "media"], [l["id"] for l in body["lines"]])
            self.assertNotIn("speakerArt", body["lines"][1])

    def test_bad_script_or_mismatched_record_cannot_publish(self):
        with self.assertRaises(ValueError):
            fallback.fetch_record(ROW, "<html>")
        with self.assertRaises(ValueError):
            fallback.build_media(ROW, SCRIPT, {"id": "other", "lines": []})


if __name__ == "__main__":
    unittest.main()
