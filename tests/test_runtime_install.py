"""轻量版组件安装回归。使用内存分片和临时目录，不加载推理依赖。"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from terrastory import config, engines, runtime_install as installer, setup


def noop(*args):
    pass


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        here = Path(__file__).parent / "_artifacts"
        here.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=here)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.downloads = self.root / "engines/downloads"
        self.downloads.mkdir(parents=True)
        self.enterContext(patch.object(config, "ENGINE_ROOT", self.root / "engines"))
        self.enterContext(patch.object(config, "ROOT", self.root / "app"))
        self.engine = engines.Engine("test", "test", "fake.worker", engines.GLM.model,
                                     lambda: None, ("example.py",))
        self.enterContext(patch.object(engines, "ACTIVE", self.engine))
        self.enterContext(patch.object(engines.Engine, "manifest", lambda _: self.manifest))
        self.enterContext(patch.object(installer.requests, "get", side_effect=AssertionError("禁止联网")))
        self.active = self.engine.directory
        self.old = self.active.with_name("test.previous")
        self.make_package()

    def make_package(self, extra=None, omit=None):
        files = {"python.exe": b"test fixture", "python312._pth": b"dummy",
                 "python312.zip": b"stdlib", "python312.dll": b"dll",
                 "Lib/site-packages/example.py": b"# fixture"}
        if extra:
            files[extra] = b"blocked"
        if omit:
            del files[omit]
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        self.raw = stream.getvalue()
        self.parts = [self.raw[:70], self.raw[70:]]
        self.manifest = dict(engine="test", version="1", base="https://example.invalid/",
                             installedBytes=sum(map(len, files.values())), files=len(files),
                             parts=[dict(bytes=len(b), sha256=hashlib.sha256(b).hexdigest(),
                                         name=str(i)) for i, b in enumerate(self.parts)])
        for i, b in enumerate(self.parts):
            (self.downloads / str(i)).write_bytes(b)

    def test_format_one_uses_component_version_and_part_hashes(self):
        installer.install(self.engine, noop, noop)
        marker = self.active / "installed.json"
        original = dict(engine="test", format=1, version="1", bytes=self.manifest["installedBytes"],
                        parts=[p["sha256"] for p in self.manifest["parts"]])
        self.assertEqual(json.loads(marker.read_bytes()), original)
        self.assertTrue(self.engine.installed())
        for changes, issue in (({"version": "0"}, "版本"),
                               ({"parts": [original["parts"][0]]}, "分片数量"),
                               ({"parts": [original["parts"][0], "0" * 64]}, "1 的 SHA-256"),
                               ({"bytes": 1}, "大小")):
            with self.subTest(changes=changes):
                marker.write_text(json.dumps(original | changes), encoding="utf-8")
                self.assertIsNone(self.engine.python())
                self.assertIn(issue, self.engine.installation_problem())
        # 旧版记录仍归本程序管理，可以直接升级。
        marker.write_text(json.dumps(original | {"version": "0"}), encoding="utf-8")
        installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())

    def test_missing_interpreter_files_and_path_configuration(self):
        installer.install(self.engine, noop, noop)
        for name in ("python.exe", "python312.dll", "python312.zip", "python312._pth",
                     "Lib/site-packages/example.py"):
            with self.subTest(name=name):
                path = self.active / name
                content = path.read_bytes()
                path.unlink()
                self.assertIsNone(self.engine.python())
                self.assertIn(name, self.engine.installation_problem())
                path.write_bytes(content)
        pth = self.active / "python312._pth"
        pth.write_text("python312.zip\n.\nLib/site-packages\nimport site\n", encoding="utf-8")
        self.assertIn(pth.name, self.engine.installation_problem())
        self.assertFalse(self.engine.installed())

    def test_existing_full_package_and_source_python_still_work(self):
        for exe, home in (("runtime/python/python.exe", "runtime/python"), ("venv/Scripts/python.exe", "venv")):
            with self.subTest(exe=exe), patch.object(config, "PY_GLM", self.root / exe):
                config.PY_GLM.parent.mkdir(parents=True)
                config.PY_GLM.write_bytes(b"fixture")
                for module in ("torch", "transformers", "torchaudio"):
                    pkg = self.root / home / "Lib/site-packages" / module
                    pkg.mkdir(parents=True)
                    (pkg / "__init__.py").touch()
                self.assertEqual(engines.GLM.python(), config.PY_GLM)
                self.assertFalse(engines.GLM.directory.exists())

    def test_only_install_recovers_previous_before_disk_check_or_download(self):
        installer.install(self.engine, noop, noop)
        self.active.rename(self.old)
        self.assertIsNone(self.engine.python())
        self.assertFalse(self.active.exists())
        self.assertTrue(self.old.exists())
        with patch.object(installer.shutil, "disk_usage", side_effect=AssertionError):
            installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())
        self.assertFalse(self.old.exists())

    def test_damaged_active_can_recover_without_removing_either_copy(self):
        installer.install(self.engine, noop, noop)
        shutil.copytree(self.active, self.old)
        (self.active / "python312.dll").unlink()
        (self.active / "note.txt").write_bytes(b"user note")
        with patch.object(installer, "_assemble", side_effect=AssertionError):
            installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())
        self.assertEqual((self.old / "note.txt").read_bytes(), b"user note")

    def test_stale_backup_is_not_activated_after_cancel_or_failed_download(self):
        installer.install(self.engine, noop, noop)
        self.active.rename(self.old)
        self.manifest["version"] = "2"
        with self.assertRaises(setup._Cancelled):
            installer.install(self.engine, noop, Mock(side_effect=setup._Cancelled))
        (self.downloads / "1").write_bytes(b"bad")
        with self.assertRaisesRegex(installer.InstallError, "本地分片 1"):
            installer.install(self.engine, noop, noop)
        self.assertFalse(self.active.exists())
        self.assertTrue((self.old / "python.exe").exists())

    def test_unrecognized_directories_are_never_switched_or_removed(self):
        for directory in (self.active, self.old):
            directory.mkdir()
            path = directory / "installed.json"
            path.write_bytes(b'{"format":1,"engine":"test"}')
            note = directory / "note.txt"
            note.write_bytes(b"manual")
            with self.assertRaisesRegex(installer.InstallError, "installed.json"):
                installer.install(self.engine, noop, noop)
            with self.assertRaises(installer.InstallError):
                installer.uninstall(self.engine)
            self.assertEqual(note.read_bytes(), b"manual")
            directory.rename(directory.with_suffix(directory.suffix + ".manual"))

    def test_missing_file_in_candidate_preserves_old_install(self):
        installer.install(self.engine, noop, noop)
        marker = self.active / "installed.json"
        original = marker.read_bytes()
        self.make_package(omit="python312.dll")
        with self.assertRaisesRegex(installer.InstallError, "python312.dll"):
            installer.install(self.engine, noop, noop, source=io.BytesIO(self.raw))
        self.assertEqual(marker.read_bytes(), original)
        self.assertTrue((self.active / "python312.dll").exists())
        self.assertFalse(self.old.exists())

    def test_interrupted_rename_rolls_back(self):
        installer.install(self.engine, noop, noop)
        rename = Path.rename

        def fail_staging(path, dest):
            if dest == self.active and path != self.old:
                raise PermissionError("occupied")
            return rename(path, dest)

        with patch.object(Path, "rename", fail_staging), self.assertRaises(PermissionError):
            installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())
        self.assertFalse(self.old.exists())

    def test_bad_manual_part_is_kept_and_replacement_does_not_mix_in_stale_bytes(self):
        part = self.downloads / "1"
        partial = self.downloads / "test-1.part"
        for bad in (self.parts[1][:-1], self.parts[1] + b"x", b"x" * len(self.parts[1])):
            part.write_bytes(bad)
            with self.assertRaisesRegex(installer.InstallError, "本地分片 1 .*替换.*移走"):
                installer.install(self.engine, noop, noop)
            self.assertEqual(part.read_bytes(), bad)
        partial.write_bytes(self.parts[0] + b"wrong prefix")
        part.write_bytes(self.parts[1])
        installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())
        self.assertEqual(part.read_bytes(), self.parts[1])

    def test_single_zip_is_offline_and_uses_the_same_digests(self):
        partial = self.downloads / "test-1.part"
        partial.write_bytes(b"keep")
        with patch.object(installer.requests, "get", side_effect=AssertionError):
            installer.install(self.engine, noop, noop, source=io.BytesIO(self.raw))
            self.assertTrue(self.engine.installed())
            for bad in (self.raw[:-1], self.raw + b"x", b"!" + self.raw[1:]):
                with self.assertRaises(installer.InstallError):
                    installer.install(self.engine, noop, noop, source=io.BytesIO(bad))
                self.assertTrue(self.engine.installed())
            self.assertEqual(partial.read_bytes(), b"keep")

    def test_progress_without_phase_uses_current_model_step(self):
        proc = Mock(stdout=['PROGRESS {"done":1,"total":2,"percent":50}'])
        proc.wait.return_value = 0
        job = setup.Job("model")
        with (patch.object(self.engine.model, "home", return_value=self.root),
              patch.object(setup, "_popen", return_value=proc) as spawn,
              patch.object(setup, "model_ready", return_value=True)):
            setup._run_model(job)
        self.assertEqual(job.items["model"]["status"], "done")
        self.assertEqual(Path(spawn.call_args.args[0][2]).name, self.engine.model.script)
        self.assertFalse(self.engine.installed())

    def test_managed_install_and_remove(self):
        models = self.root / "models"
        models.mkdir()
        self.assertIsNone(self.engine.python())
        job = setup.Job("runtime")
        setup._run(job)
        self.assertEqual(job.status, "done", (job.error, job.hint))
        self.assertEqual(self.engine.command()[1:], ["-u", "-m", "fake.worker"])
        pth = (self.engine.directory / "python312._pth").read_text().splitlines()
        self.assertEqual((self.engine.directory / pth[2]).resolve(), config.ROOT)
        installer.uninstall(self.engine)
        self.assertTrue(models.exists())
        self.assertIsNone(self.engine.python())
        self.assertTrue((self.downloads / "1").exists())

    def test_corrupt_retry_preserves_active_and_verified_part(self):
        installer.install(self.engine, noop, noop)
        (self.downloads / "1").write_bytes(b"x" * len(self.parts[1]))
        with self.assertRaisesRegex(installer.InstallError, "SHA-256"):
            installer.install(self.engine, noop, noop)
        self.assertTrue(self.engine.installed())
        self.assertEqual((self.downloads / "test-1.part").read_bytes(), self.parts[0])
        (self.downloads / "0").unlink()
        (self.downloads / "1").write_bytes(self.parts[1])
        with patch.object(installer.requests, "get", side_effect=AssertionError):
            installer.install(self.engine, noop, noop)

    def test_resume_checks_http_offset_and_range_ignored(self):
        for status in (200, 206):
            with self.subTest(status=status):
                output = self.downloads / "test-1.part"
                output.write_bytes(self.raw[:75])
                (self.downloads / "1").unlink(missing_ok=True)
                with patch.object(installer.requests, "get") as get:
                    response = get.return_value.__enter__.return_value
                    response.status_code = status
                    response.headers = {"Content-Range": "bytes 5-999/1000"}
                    response.iter_content.return_value = [self.parts[1][5 if status == 206 else 0:]]
                    installer.install(self.engine, noop, noop)
                    self.assertEqual(get.call_args.kwargs["headers"]["Range"], "bytes=5-")
                    self.assertTrue(self.engine.installed())

    def test_unavailable_part_offers_full_zip_not_a_slice(self):
        part = {"name": "component-v1.zip.002"}
        with patch.object(installer.requests, "get") as get:
            for status in (404, 410):
                response = get.return_value.__enter__.return_value
                response.status_code = status
                with self.assertRaises(installer.InstallError) as failure:
                    list(installer._chunks(self.manifest["base"], part, None, 10))
                message = str(failure.exception)
                self.assertIn(f"HTTP {status}", message)
                self.assertIn("导入环境 ZIP", message)
                self.assertIn("完整的 component-v1.zip，", message)
                response.iter_content.assert_not_called()

    def test_network_interruption_preserves_prefix_and_active_install(self):
        installer.install(self.engine, noop, noop)
        (self.downloads / "1").unlink()
        partial = self.downloads / "test-1.part"

        def interrupted():
            yield self.parts[1][:5]
            raise installer.requests.ConnectionError("offline")

        with patch.object(installer.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = interrupted()
            with self.assertRaisesRegex(installer.InstallError, "导入环境 ZIP"):
                installer.install(self.engine, noop, noop)
            self.assertEqual(partial.read_bytes(), self.raw[:75])
            self.assertTrue(self.engine.installed())
            response.status_code = 206
            response.headers = {"Content-Range": "bytes 6-999/1000"}
            with self.assertRaisesRegex(installer.InstallError, "起点"):
                installer.install(self.engine, noop, noop)
            self.assertEqual(partial.read_bytes(), self.raw[:75])
            response.headers = {"Content-Range": "bytes 5-999/1000"}
            response.iter_content.return_value = [self.parts[1][5:]]
            installer.install(self.engine, noop, noop)
            self.assertEqual(get.call_args.kwargs["headers"]["Range"], "bytes=5-")
            self.assertTrue(self.engine.installed())

    def test_cancel_and_path_guard(self):
        job = setup.Job("runtime")
        job.cancelled = True
        setup._run(job)
        self.assertEqual(job.status, "cancelled")
        self.make_package("../outside")
        with self.assertRaises(installer.InstallError):
            installer.install(self.engine, noop, noop)
        self.assertFalse(self.engine.directory.exists())
        self.engine.directory.mkdir()
        with self.assertRaises(installer.InstallError):
            installer.uninstall(self.engine)
        self.assertTrue(self.engine.directory.is_dir())

    def test_dub_does_not_fetch_library_or_reinstall_ready_components(self):
        installer.install(self.engine, noop, noop)
        with patch.object(setup, "voices_ready", return_value=True), \
             patch.object(setup, "model_ready", return_value=True), \
             patch.object(setup, "_run_bootstrap", side_effect=AssertionError), \
             patch.object(setup, "_run_model", side_effect=AssertionError), \
             patch.object(setup, "_run_runtime", side_effect=AssertionError):
            job = setup.Job("dub")
            setup._run(job)
            self.assertEqual(job.status, "done")
            self.assertEqual(set(job.items), {"runtime", "model", "voices"})
            self.assertFalse(setup.missing_dub())
