"""轻量版发布边界。测试只在临时目录内使用合成文件，不编译、不启动、不停止应用。"""
from __future__ import annotations

import io
import stat
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from pack import build_pack as pack, selfcheck


class PackContentTests(unittest.TestCase):
    def setUp(self):
        folder = HERE / "_artifacts"
        folder.mkdir(exist_ok=True)
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=folder))
        self.root = Path(tmp) / "source"
        self.out = Path(tmp) / "dist"
        self.tree = self.out / "terrastory-portable-lite"
        self.tree.mkdir(parents=True)
        self.enterContext(patch.multiple(pack, ROOT=self.root, OUT=self.out))
        self.enterContext(patch.object(pack, "log"))
        self.enterContext(redirect_stderr(io.StringIO()))

    @staticmethod
    def put(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        return path

    def source(self):
        for rel in pack._app_fixed_files() | {
            "web/index.html", "web/app.js", "web/sim/engine-4.js", "web/sim/sim-faces.js",
            "web/style.css", "terrastory/__init__.py", "terrastory/portrait_assets.py",
        }:
            self.put(self.root / rel)

    def test_copy_app_ignores_unlisted_material(self):
        self.source()
        extra = ("web/demo.tstory", "web/sim/demo.png", "web/preview.html", "web/test/sample.js",
                 "web/fonts/user.woff2", "web/creations/project.json", "web/backup.mp3",
                 "terrastory/test_scene.py", "terrastory/backup.json", "pipeline/oss/edit.mp4",
                 "pipeline/oss/ui/shot.png", "pipeline/oss/unlisted.js", "pipeline/seed/voice.wav")
        for rel in extra:
            self.put(self.root / rel)
        pack.copy_app(self.tree)
        self.assertTrue(pack.audit_user_content(self.tree)["ok"])
        for rel in extra:
            self.assertFalse((self.tree / "app" / rel).exists(), rel)
        for rel in ("web/terrastory-icon.ico",
                    "web/fonts/NotoSansHans-Medium.woff2", "pipeline/oss/ui/ui_speaker.png",
                    "pipeline/oss/fonts/NotoSans.ttf", "web/sim/char-local.json",
                    "web/sim/engine-4.js", "web/sim/sim-faces.js", "desktop/library-index.js", "desktop/portrait-assets.js",
                    "terrastory/portrait_assets.py", "terrastory/engine-glm.json"):
            self.assertTrue((self.tree / "app" / rel).is_file(), rel)

    def test_release_tree_rejects_personal_files_and_directories(self):
        for rel in ("app/web/scene.tstory", "app/terrastory/Test.MP3", "creations/example.json",
                    "app/creations/asset.png", "app/web/sim/private.JPG", "app/web/secret.zip",
                    "app/pipeline/oss/ui/preview.png", "app/desktop/demo.webm", "art.mp4",
                    "runtime/electron/user.mp3", "runtime/python/Lib/site-packages/a/secret.tstory"):
            path = self.put(self.tree / rel)
            with self.subTest(rel=rel), self.assertRaises(SystemExit):
                pack.audit_user_content(self.tree)
            self.assertEqual(path.read_bytes(), b"test")
            path.unlink()
            parent = path.parent
            while parent != self.tree:
                parent.rmdir()
                parent = parent.parent
        (self.tree / "creations").mkdir()
        with self.assertRaises(SystemExit):
            pack.audit_user_content(self.tree)

    def test_vendor_libraries_remain_usable(self):
        expected = ("runtime/python/Lib/site-packages/scipy/io/tests/data/sample.wav",
                    "runtime/python/Lib/site-packages/numpy/core/tests/data/a.npz",
                    "runtime/electron/resources/default_app.asar", "runtime/python/python312.zip",
                    "_internal/base_library.zip", "TerraStory.exe", "VERSION",
                    "tools/selfcheck.py", "NOTICE.txt", "Apache-2.0.txt", "LICENSE.txt", "app/app.py")
        for rel in expected:
            self.put(self.tree / rel)
        self.assertTrue(pack.audit_user_content(self.tree)["ok"])
        self.assertEqual(pack.audit_forbidden(self.tree, "lite"), [])
        self.assertTrue(self.check_zip(expected + ("PACK_INFO.json", "PART2.ok"))["ok"])

    def check_zip(self, names, symlink=False):
        path = self.out / "synthetic.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for rel in names:
                entry = zipfile.ZipInfo(self.tree.name + "/" + rel)
                if symlink:
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(entry, b"test")
        return pack.audit_zip_contents([{"name": path.name}])

    def test_zip_rechecks_paths_even_if_staging_was_clean(self):
        for rel in ("creations/work.json", "app/web/example.tstory", "app/web/private.png",
                    "app/pipeline/oss/../secret.png", "app/terrastory/movie.mp4",
                    "runtime/python/../../x", "runtime/python/users/clip.wav",
                    "app/web/sim/extra.json", "app/web/drafts/ref.js", "runtime/creations/x",
                    "tools/user.bat", "runtime/python/..\\secret.py"):
            with self.subTest(rel=rel), self.assertRaises(SystemExit):
                self.check_zip([rel])
        with self.assertRaises(SystemExit):
            self.check_zip(["app/web/app.js"], symlink=True)
        with self.assertRaises(SystemExit):
            self.check_zip(["app/web/a.js", "app/web/A.js"])

    def test_linked_source_directory_rejected_before_copy(self):
        self.source()
        with patch.object(pack, "_linked", side_effect=lambda p: p == self.root / "web/sim"):
            with self.assertRaises(SystemExit):
                pack.copy_app(self.tree)
        self.assertFalse((self.tree / "app/web/sim/engine-4.js").exists())

    def test_launchers_stop_is_scoped_to_this_install(self):
        text = pack.STOP_BAT
        self.assertIn(r'set "EXE=%~dp0..\TerraStory.exe"', text)
        self.assertIn('set "TERRASTORY_ROOT="', text)
        self.assertIn('"%EXE%" --stop', text)
        self.assertNotIn("Get-Process", text)
        self.assertNotIn("taskkill", text.lower())


class SelfCheckTests(unittest.TestCase):
    def setUp(self):
        folder = HERE / "_artifacts"
        folder.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=folder)))
        self.root = root
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.multiple(selfcheck, ROOT=root, APP=root / "app", DATA=root / "app/data",
                                        ELECTRON=root / "electron.exe", warns=[], fails=[], pending=[]))

    def test_missing_or_invalid_parts_give_recovery(self):
        for raw in ['{"parts":2}', '{"parts":"2"}', '{"parts":true}', '[]', '{', 'null']:
            with self.subTest(raw=raw):
                (self.root / "PACK_INFO.json").write_text(raw, encoding="utf8")
                selfcheck.fails.clear()
                selfcheck.check_pack_parts()
                self.assertEqual(len(selfcheck.fails), 1)
        (self.root / "PACK_INFO.json").write_text('{"parts":2}', encoding="utf8")
        (self.root / "PART2.ok").touch()
        selfcheck.fails.clear()
        selfcheck.check_pack_parts()
        self.assertFalse(selfcheck.fails)

    def test_new_install_and_corrupt_catalog(self):
        selfcheck.check_data()
        self.assertTrue(selfcheck.pending)
        self.assertFalse(selfcheck.fails or selfcheck.warns)
        self.assertFalse(selfcheck.DATA.exists())
        catalog = selfcheck.DATA / "library/catalog.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_text("[]", encoding="utf8")
        selfcheck.check_data()
        self.assertTrue(selfcheck.warns)
        selfcheck.warns.clear()
        catalog.write_text('[{"id":"foo"}]', encoding="utf8")
        selfcheck.check_data()
        self.assertFalse(selfcheck.fails or selfcheck.warns)

    def test_reading_install_needs_no_inference_or_subprocess(self):
        from terrastory import engines
        with patch.object(engines, "ACTIVE") as engine, patch("subprocess.Popen") as launch, \
                patch.object(selfcheck.importlib.util, "find_spec", return_value=True) as spec:
            engine.installed.return_value = False
            engine.python.return_value = None
            selfcheck.check_deps()
            self.assertFalse(selfcheck.fails or selfcheck.warns)
            launch.assert_not_called()
            engine.model.ready.assert_not_called()
            self.assertNotIn("torch", [c.args[0] for c in spec.call_args_list])
            self.assertIn("未安装配音环境", self.output.getvalue())

    def test_write_check_preserves_old_user_file(self):
        selfcheck.ELECTRON.touch()
        existing = self.root / ".write_probe"
        existing.write_bytes(b"keep")
        selfcheck.check_desktop()
        self.assertFalse(selfcheck.fails)
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse(list(self.root.glob(".ts_check_*")))


if __name__ == "__main__":
    unittest.main()
