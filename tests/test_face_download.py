"""普通章节和全量立绘下载的离线回归测试。只在临时目录生成合成 PNG。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from pipeline import bootstrap, fetch_assets as fa
from terrastory import config


def png(color):
    data = io.BytesIO()
    Image.new("RGBA", (12, 10), color).save(data, "PNG")
    return data.getvalue()


def fixture():
    return {"slot": {
        "groups": [{"base": f"slot/body${g}", "mode": "face_overlay",
                    "faceRect": {"x": 1, "y": 1, "w": 4, "h": 3}} for g in (1, 2)],
        "array": [{"group": g - 1, "name": f"{i}${g}", "face": f"slot/{i}${g}",
                   "alias": f"face{g}{i}"} for g in (1, 2) for i in (1, 2, 3)],
    }, "flat": {"groups": [], "array": [{"name": "flat", "image": "flat/flat"}]}}


class FaceDownloadTests(unittest.TestCase):
    def setUp(self):
        parent = HERE / "_artifacts"
        parent.mkdir(exist_ok=True)
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=parent))
        self.root = Path(tmp)
        self.data = self.root / "data"
        self.assets = self.data / "assets"
        self.assets.mkdir(parents=True)
        self.table = fixture()
        self.enterContext(patch.multiple(config, DATA=self.data, ROOT=self.root))
        self.enterContext(patch.multiple(bootstrap, DATA=self.data, ROOT=self.root))
        self.enterContext(patch.multiple(fa, ASSETS=self.assets, INDEX_DIR=self.assets / "_index",
                                         SCRIPTS_DIR=self.assets / "scripts"))
        self.enterContext(patch.object(fa, "fetch_meta", return_value=(self.table, {})))
        self.enterContext(patch.object(fa, "log"))
        self.enterContext(patch.object(fa.requests.Session, "get", side_effect=self.request))
        self.resolver = fa.Resolver(self.table, fa.Indexes(None))
        self.requested = []
        self.missing = set()
        self.cli = ["--workers", "1", "--max-workers", "1", "--min-interval", "0"]

    def request(self, url, **kwargs):
        self.assertTrue(url.startswith(fa.CDN + "/avg/characters/"))
        name = url.rsplit("/", 1)[-1]
        self.requested.append(name)
        return SimpleNamespace(status_code=404 if name in self.missing else 200, content=png("green"))

    def test_bulk_retries_network_but_can_allow_all_404(self):
        idx = fa.Indexes(None)
        idx.ver = "fake"
        self.enterContext(patch.object(idx, "load", return_value=True))
        self.enterContext(patch.object(fa, "Indexes", return_value=idx))
        self.enterContext(patch.object(fa, "_story_variables", return_value={}))

        def make(cat):
            return [fa.Need(cat, cat, ["unused"], cat + "/test.png")]

        self.enterContext(patch.object(fa, "all_images", return_value=make("image")))
        backgrounds = self.enterContext(patch.object(fa, "all_backgrounds", return_value=make("background")))
        self.enterContext(patch.object(fa, "_audio_needs", return_value=(make("audio"), make("music"))))
        cmd = self.cli + ["--all", "--require-complete"]
        with patch.object(fa.Http, "fetch", return_value=("missing", 0)) as get:
            self.assertEqual(fa.main(cmd), 1)
            cmd.append("--allow-upstream-missing")
            self.assertEqual(fa.main(cmd), 0)
            for reason in ("fail", "corrupt"):
                get.return_value = (reason, 0)
                self.assertEqual(fa.main(cmd), 1)
            get.return_value = ("missing", 0)
            backgrounds.return_value = []
            self.assertEqual(fa.main(cmd), 1)

    def test_bad_candidates_do_not_destroy_previous_or_mask_error(self):
        path = self.assets / "old.png"
        path.write_bytes(b"previous")
        client = fa.Http(workers=1, max_workers=1, min_interval=0, retries=0)
        self.addCleanup(client.sess.close)
        absent = SimpleNamespace(status_code=404)
        with patch.object(client.sess, "get") as get:
            for first, expected in [(absent, "missing"), (TimeoutError(), "fail"),
                                    (SimpleNamespace(status_code=502), "fail"),
                                    (SimpleNamespace(status_code=200, content=b"html"), "corrupt")]:
                get.side_effect = [first, absent]
                self.assertEqual(client.fetch(["one", "two"], path, kind="portrait"), (expected, 0))
                self.assertEqual(path.read_bytes(), b"previous")
            real = png("red")
            get.side_effect = [absent, SimpleNamespace(status_code=200, content=real)]
            self.assertEqual(client.fetch(["one", "two"], path, kind="portrait"), ("ok", len(real)))
            self.assertEqual(path.read_bytes(), real)
            self.assertFalse(list(path.parent.glob("*.part")))

    def test_truncation_and_empty_metadata(self):
        path = self.assets / "background" / "demo.png"
        path.parent.mkdir()
        broken = fa.PNG_MAGIC + bytes(fa.PNG_MIN_BYTES)
        path.write_bytes(broken)
        self.assertFalse(fa.asset_valid(path))
        self.assertEqual(fa.content_problem(broken, "png"), "png-truncated")
        for payload in ([], {}, None, {"message": "bad response"}, {"actor": {}}):
            self.assertFalse(fa.valid_meta("character.json", payload))
        self.assertTrue(fa.valid_meta("character.json", self.table))

    def test_portrait_cutin_downloads_the_correct_face(self):
        refs = fa.parse_script('[CharacterCutin(widgetId="a", name="slot#2$2")]\n'
                               '[CharacterCutin(widgetId="a")]')
        self.assertEqual([n.local for n in fa.build_needs(refs, self.resolver)],
                         ["characters/slot/body$2.png", "characters/slot/2$2.png"])

    def test_parse_group_alias_default_and_flat(self):
        for token, body, face in [
            ("slot", "body$1", "1$1"), ("slot#3", "body$1", "3$1"),
            ("slot#2$2", "body$2", "2$2"), ("slot$2", "body$2", "1$2"),
            ("slot@FACE22", "body$2", "2$2"), ("slot#99$2", "body$2", "1$2"),
            ("slot#bad", "body$1", "1$1"), ("slot@x", "body$1", "1$1"),
        ]:
            with self.subTest(token=token):
                self.assertEqual(self.resolver.character(token).local, f"characters/slot/{body}.png")
                self.assertEqual(self.resolver.expression(token).local, f"characters/slot/{face}.png")
        self.assertIsNone(self.resolver.expression("flat"))
        self.assertIsNone(self.resolver.character("../oops"))
        self.assertIsNone(self.resolver.character("CON"))

    def test_chapter_downloads_only_used_faces_and_reuses_local_cache(self):
        script = ('[charslot(name="slot#2$1")]\n'
                  '[Character(name="slot#3$1",name2="slot#2$1")]\n')
        refs = fa.parse_script(script)
        needs = fa.build_needs(refs, self.resolver)
        self.assertEqual(len(needs), 3)
        self.assertEqual([n.refs for n in needs], [3, 2, 1])
        # 用缓存里的可用脸片覆盖普通素材库里已损坏的历史文件。
        rel = "characters/slot/2$1.png"
        cached = self.root / "creations/expressions" / rel
        cached.parent.mkdir(parents=True)
        cached.write_bytes(png("blue"))
        broken = self.assets / rel
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"not a png")
        self.enterContext(patch.object(fa, "scene_story", return_value=("one", script)))
        cmd = self.cli + ["--scene", "s", "--require-complete"]
        self.assertEqual(fa.main(cmd), 0)
        self.assertCountEqual(self.requested, ["body$1.png", "3$1.png"])
        self.assertEqual(broken.read_bytes(), b"not a png")
        self.assertEqual(cached.read_bytes(), png("blue"))
        self.assertEqual(fa.need_file(needs[1]), cached)
        self.assertTrue(fa.asset_valid(self.assets / "characters/slot/3$1.png"))
        row = self.scene_report()
        self.assertEqual((row["required"], row["have"], row["downloaded"], row["missing"]), (3, 1, 2, 0))
        self.assertEqual(row["per_category"]["expression"]["downloaded"], 2)
        self.assertEqual(row["per_category"]["character"]["downloaded"], 1)
        self.assertCountEqual(row["portraits"]["expression"], [rel, "characters/slot/3$1.png"])
        manifest = fa.load_manifest()["assets"]
        self.assertEqual(manifest[rel]["cat"], "expression")
        self.assertTrue(manifest[rel]["cached"])
        self.assertEqual(manifest["characters/slot/body$1.png"]["cat"], "character")
        self.requested.clear()
        self.assertEqual(fa.main(cmd), 0)
        self.assertEqual(self.requested, [])

    def scene_report(self):
        return json.loads((self.assets / "coverage_scenes.json").read_text("utf-8"))["scenes"]["s"]

    def test_missing_face_can_be_retried_without_masking_missing_bodies(self):
        self.enterContext(patch.object(fa, "scene_story", return_value=("one", '[charslot(name="slot#2$1")]')))
        cmd = self.cli + ["--scene", "s", "--require-complete"]
        self.missing = {"2$1.png", "body$1.png"}
        self.assertEqual(fa.main(cmd + ["--allow-missing-expressions"]), 1)
        self.missing.remove("body$1.png")
        self.assertEqual(fa.main(cmd), 1)
        self.assertEqual(fa.main(cmd + ["--allow-missing-expressions"]), 0)
        row = self.scene_report()
        self.assertEqual(row["missing"], 1)
        self.assertEqual(row["per_category"]["expression"]["missing"], 1)
        self.assertEqual(row["per_category"]["character"]["missing"], 0)
        self.requested.clear()
        self.missing.clear()
        self.assertEqual(fa.main(cmd), 0)
        self.assertEqual(self.requested, ["2$1.png"])
        self.assertEqual(self.scene_report()["missing"], 0)

    def test_opt_in_all_and_validation(self):
        (self.assets / "character.json").write_text(json.dumps(self.table), "utf-8")
        cmd = self.cli + ["--all-chars", "--batch", "1"]
        self.assertEqual(fa.main(cmd), 0)
        self.assertCountEqual(self.requested, ["body$1.png", "body$2.png", "flat.png"])
        self.assertEqual(bootstrap._portrait_check(), {"character": (3, 3), "expression": (0, 6)})
        self.requested.clear()
        self.assertEqual(fa.main(cmd + ["--with-expressions"]), 0)
        self.assertEqual(len(self.requested), 6)
        self.assertEqual(bootstrap._portrait_check(), {"character": (3, 3), "expression": (6, 6)})
        report = json.loads((self.assets / "coverage_characters.json").read_text("utf-8"))
        self.assertEqual(report["per_category"]["expression"]["downloaded"], 6)
        self.assertTrue(report["with_expressions"])
        broken = self.assets / "characters/slot/3$1.png"
        broken.write_bytes(broken.read_bytes()[:-2])
        self.assertEqual(bootstrap._portrait_check()["expression"], (5, 6))
        self.assertIsNotNone(fa.content_problem(broken.read_bytes(), "portrait"))
        self.requested.clear()
        self.assertEqual(fa.main(cmd + ["--with-expressions"]), 0)
        self.assertEqual(self.requested, ["3$1.png"])

    def test_event_deduplicates_faces_across_chapters(self):
        scripts = {
            "first.txt": '[charslot(name="slot#1$1")]',
            "next.txt": '[Character(name="slot#1$1",name2="slot#3$1")]',
        }
        self.enterContext(patch.object(fa, "_story_variables", return_value={}))
        self.enterContext(patch.object(fa, "fetch_event_scripts", return_value=(scripts, [])))
        cmd = self.cli + ["--event", "demo", "--require-complete"]
        self.missing.add("3$1.png")
        self.assertEqual(fa.main(cmd), 1)
        self.assertCountEqual(self.requested, ["body$1.png", "1$1.png", "3$1.png"])
        coverage = json.loads((self.assets / "coverage_demo.json").read_text("utf-8"))
        self.assertEqual(coverage["per_category"]["expression"]["missing"], 1)
        self.assertEqual(coverage["per_chapter"]["first.txt"]["missing"], 0)
        self.assertEqual(coverage["per_chapter"]["next.txt"]["required"], 3)
        self.assertEqual(fa.main(cmd + ["--allow-missing-expressions"]), 0)
        self.missing.clear()
        self.assertEqual(fa.main(cmd), 0)

    def test_all_missing_faces_are_reported_separately(self):
        cmd = self.cli + ["--all-chars", "--with-expressions", "--require-complete"]
        self.missing.add("3$1.png")
        self.assertEqual(fa.main(cmd), 1)
        paths = fa.all_characters(self.table, with_expressions=True)
        self.assertEqual(fa.portrait_stats(paths), {
            "character": dict(required=3, available=3, missing=0),
            "expression": dict(required=6, available=5, missing=1),
        })
        self.assertEqual(fa.main(cmd + ["--allow-missing-expressions"]), 0)
        self.assertEqual(fa.main(cmd + ["--allow-upstream-missing"]), 0)
        self.requested.clear()
        self.missing.clear()
        self.assertEqual(fa.main(cmd), 0)
        self.assertEqual(self.requested, ["3$1.png"])

    def test_invalid_face_reference_cannot_escape_its_group(self):
        for path in ("../abc", "D:/foo", "slot/../../foo", "other/1", "slot/NUL", "slot/body$1"):
            table = fixture()
            table["slot"]["array"][0]["face"] = path
            self.assertIsNone(fa.Resolver(table, fa.Indexes(None)).expression("slot"))
            self.assertEqual(len(fa.all_characters(table, with_expressions=True)), 8)

    def test_bootstrap_opt_in_rechecks_preexisting_installation(self):
        def assets_step(enabled):
            args = SimpleNamespace(workers=1, interval=.12, text_only=False, with_expressions=enabled)
            return next(s for s in bootstrap.build_steps(args) if s.name == "assets")
        self.assertFalse(any("--with-expressions" in c for c in assets_step(False).cmds))
        step = assets_step(True)
        self.assertTrue(any("--all-chars" in c and "--with-expressions" in c for c in step.cmds))
        for c in step.cmds:
            if "--all" in c or "--all-chars" in c:
                self.assertIn("--require-complete", c)
                self.assertIn("--allow-upstream-missing", c)
        runner = bootstrap.Runner(SimpleNamespace())
        record = {"done": True, "story_audio_sha256": "test"}
        state = {"steps": {"assets": record}}
        with patch.object(bootstrap, "_audio_table_digest", return_value="test"), \
             patch.object(bootstrap, "probe_step", return_value={"missing": []}):
            self.assertFalse(runner.step_done_already(step, state)[0])
            self.assertTrue(runner.step_done_already(assets_step(False), state)[0])
            record["with_expressions"] = True
            self.assertTrue(runner.step_done_already(step, state)[0])


if __name__ == "__main__":
    unittest.main()
