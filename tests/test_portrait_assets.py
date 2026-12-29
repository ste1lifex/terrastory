"""普通演出和本地缓存的离线回归，不访问正式数据。"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from pipeline.build_thumbs import pick_source
from terrastory import config, portrait_assets as portraits

FACE = "characters/actor/2$1.png"
BODY = "characters/actor/actor$1.png"
ROOT = Path(__file__).resolve().parent.parent


def sample(color):
    buf = io.BytesIO()
    Image.new("RGBA", (16, 12), color).save(buf, "PNG")
    return buf.getvalue()


class PortraitAssetsTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / "tests/_artifacts"
        folder.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=folder))).resolve()
        self.enterContext(patch.multiple(config, ROOT=self.root, DATA=self.root / "data"))

    def put(self, rel, color):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(sample(color))
        return p

    def test_cache_priority_and_repair_without_process_restart(self):
        a = self.put("creations/expressions/" + FACE, "red")
        b = self.put("creations/assets/" + FACE, "cyan")
        c = self.put("data/assets/" + FACE, "blue")
        lookup = portraits.find_portrait
        self.assertEqual(lookup(FACE), c)
        c.write_bytes(b"bad")
        self.assertEqual(lookup(FACE), b)
        b.write_bytes(b"")
        self.assertEqual(lookup(FACE), a)
        c.write_bytes(sample("green"))
        self.assertEqual(lookup(FACE), c)
        b.write_bytes(sample("cyan"))

    def test_portable_fallback_and_restricted_file_names(self):
        (self.root / "runtime/python").mkdir(parents=True)
        self.put("creations/expressions/" + FACE, "red")
        pack = self.root / "app"
        with patch.multiple(config, ROOT=pack, DATA=pack / "data"):
            self.assertEqual(portraits.projects_dir(), self.root / "creations")
            self.assertEqual(portraits.find_portrait(FACE), self.root / "creations/expressions" / FACE)
            self.assertFalse(config.DATA.exists())
            for unsafe in ("../outside", "characters/actor/../a.png", "characters/nul/file.png",
                           "characters/actor/CON.png", "characters/actor/face.svg", "logs/actor/p.png"):
                self.assertFalse(portraits.valid_path(unsafe))
                self.assertIsNone(portraits.find_portrait(unsafe))
        self.assertIsNone(portraits.find_portrait(FACE, assets=self.root / "unrelated"))

    def test_linked_folder_is_not_a_cache(self):
        self.put("other/" + FACE, "blue")
        private = self.root / "creations"
        private.mkdir()
        try:
            (private / "expressions").symlink_to(self.root / "other", target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            # Windows 普通用户一般没有符号链接权限，测试目录内的联接同样必须被拒绝。
            import _winapi
            junction = private / "expressions"
            _winapi.CreateJunction(str(self.root / "other"), str(junction))
            self.addCleanup(junction.rmdir)
        self.assertIsNone(portraits.find_portrait(FACE))

    def test_overlay_never_used_as_actor_thumbnail(self):
        face = self.put("data/assets/" + FACE, "red")
        self.assertIsNone(pick_source(face.parent, {"actor/2$1"}))
        body = self.put("data/assets/" + BODY, "blue")
        self.assertEqual(pick_source(face.parent, {"actor/2$1"}), body)

    @unittest.skipUnless(shutil.which("node"), "需要 Node")
    def test_player_expression_composition(self):
        subprocess.run(["node", "tests/ui/test-sim-faces.mjs"], cwd=ROOT, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "需要 Node")
    def test_desktop_resolver_keeps_group_and_respects_portable_cache(self):
        (self.root / "runtime/python").mkdir(parents=True)
        app = self.root / "app"
        self.put("app/data/assets/characters/other/2$1.png", "blue")
        face = self.put("creations/expressions/" + FACE, "red")
        self.put("app/data/assets/" + BODY, "cyan")
        raw = """const {findPortrait} = require('./desktop/portrait-assets');
const root=process.argv[1];
console.log(JSON.stringify(process.argv.slice(2).map(s=>findPortrait(root,s))));"""
        output = subprocess.check_output(["node", "-e", raw, str(app), "assets/" + FACE, "assets/avg/" + BODY,
                                          "assets/characters/unknown/2$1.png", "../data/" + FACE],
                                         cwd=ROOT, text=True, encoding="utf8")
        self.assertEqual(json.loads(output), [str(face), str(app / "data/assets" / BODY), None, None])
