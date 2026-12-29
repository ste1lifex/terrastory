"""不启动服务、无网络或模型。所有测试数据只写临时测试树。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import bootstrap, build_sim_data, fetch_assets, fetch_library, fetch_story_text
from terrastory import setup

# 在独立测试树内用固定响应替代网络，实际运行下载编排、分片写入和两种索引。
FAKE_SOURCE = r"""
import json
from pipeline import source
groups = {g: {"directory": f"/{g}.json", "bundle-is" if g == "roguelike" else g: f"/assets/{g}-body.json"}
          for g in source.GROUPS.values()}
def index(*, need_media=True):
    import sys
    assert not need_media
    assert "--scene" not in sys.argv, "选章应使用已有目录"
    return {"bundle":"test", "groups":groups, "media":{}}
def fetch(url):
    for group in groups:
        if url.endswith("/" + group + ".json"):
            return json.dumps([dict(id=group, groupId="is" if group=="roguelike" else group,
                                    title_zh="测试剧情", chapterTitle="故事", categoryTitle="活动剧情")]).encode()
        if url.endswith("/" + group + "-body.json"):
            body = dict(id=group, lines=[dict(id="line", zh="今夜的星空", spk_zh="测试角色")])
            return json.dumps({group:body} if group=="roguelike" else body).encode()
    raise AssertionError(url)
source.parse_bundle_index = index
source.http_get = fetch
raise SystemExit(source.main())
"""

CHECK = r"""
from terrastory import setup, config, search
assert not setup.reading_info()["ready"]
job = setup.Job("catalog")
setup._run(job)
assert job.status == "done", (job.error, job.log)
assert setup.reading_info()["total"] == 4
assert not config.SCENE.exists()
job = setup.Job("chapter", scene_id="reader")
setup._run(job)
assert job.status == "done", (job.error, job.log)
assert [p.name for p in config.SCENE.iterdir()] == ["reader.json"]
assert setup.reading_info()["count"] == 1
job = setup.Job("reading")
setup._run(job)
assert job.status == "done", (job.error, job.log[-16:])
assert job.items["indexes"]["unit"] == "steps"
assert job.items["indexes"]["done"] == 2
assert setup.reading_info()["count"] == 4
assert setup.indexes_ready()
assert not (config.LIBRARY / "media").exists()
assert not config.VOICES.exists()
assert search.get_searcher().search("今夜")["results"]
assert search.get_pinyin_index() is not None
print("reading-only OK")
"""


class SetupTests(unittest.TestCase):
    def setUp(self):
        place = HERE / "_artifacts"
        place.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=place)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_stage_skips_cdn_index_for_known_script_audio(self):
        story = self.base / "story"
        story.mkdir()
        (story / "story_variables.json").write_text(
            '{"waterbubble_h":"Sound_Beta_2/Player/p_imp/p_imp_waterbubble_h"}', encoding="utf-8")
        script = '[PlaySound(key="$waterbubble_h")]'
        args = SimpleNamespace(scene=["test"], refresh_index=False, dry_run=True)
        with patch.object(fetch_assets.config, "DATA", self.base), \
             patch.object(fetch_assets, "ASSETS", self.base / "assets"), \
             patch.object(fetch_assets, "scene_story", return_value=("unit", script)), \
             patch.object(fetch_assets.Indexes, "load", side_effect=AssertionError("不需要音频索引")):
            result, = fetch_assets.run_scenes(None, {}, args, {})
        self.assertEqual(result["required"], 1)
        self.assertEqual(result["todo"], 1)

    def test_stage_uses_simulator_audio_paths_without_cdn_search(self):
        variables = {
            "waterbubble_h": "Sound_Beta_2/Player/p_imp/p_imp_waterbubble_h",
            "drift_loop": "Sound_Beta_2/Music/act9d0d0/m_avg_drift_loop",
            "invalid": "Sound_Beta_2/../../elsewhere",
            "number": 42,
        }
        indexes = fetch_assets.Indexes(None)
        indexes.sound["p_atk_waterbubble_h"] = fetch_assets.AUDIO_ROOT + "player/p_atk/p_atk_waterbubble_h"
        indexes.sound["d_avg_tick"] = fetch_assets.AUDIO_ROOT + "avg/d_avg_tick"
        resolver = fetch_assets.Resolver({}, indexes, variables)
        sound = resolver.sound("$waterbubble_h")
        self.assertEqual(sound.local, "audio/player/p_imp/p_imp_waterbubble_h.mp3")
        self.assertEqual(sound.urls, [fetch_assets.CDN + "/" + sound.local])
        self.assertEqual(resolver.music("$drift_loop").local, "audio/music/act9d0d0/m_avg_drift_loop.mp3")
        self.assertEqual(resolver.sound("$tick").local, "audio/avg/d_avg_tick.mp3")
        self.assertIsNone(resolver.audio_path("$invalid"))
        self.assertIsNone(resolver.audio_path("$number"))

    _cw_variables = {
        "AlarmEnter": "Sound_Beta_2/Battle/B_UI/B_UI_AlarmEnter",
        "waterbubble_h": "Sound_Beta_2/Player/P_Imp/P_Imp_WaterBubble_H",
        "ekg_loop": "Sound_Beta_2/Dialog/D_Avg_EKG_Loop",
        "alias": "sound_beta_2/dialog/d_avg_ekg_loop",
        "bad": "sound_beta_2/player/../../outside",
        "number": 42,
    }
    _cw_audio = [
        "audio/battle/b_ui/b_ui_alarmenter.mp3",
        "audio/player/p_imp/p_imp_waterbubble_h.mp3",
        "audio/dialog/d_avg_ekg_loop.mp3",
    ]

    def _audio_cli(self):
        """运行真实命令行分支，截取发给下载器的全部任务，不依赖已有 MP3。"""
        assets, story = self.base / "assets", self.base / "story"
        self.enterContext(patch.object(fetch_assets.config, "DATA", self.base))
        self.enterContext(patch.multiple(fetch_assets, ASSETS=assets,
                                         INDEX_DIR=assets / "_index", SCRIPTS_DIR=assets / "scripts"))
        self.enterContext(patch.object(fetch_story_text, "STORY_DIR", story))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("不应联网")))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("不应联网")))
        get = self.enterContext(patch.object(fetch_story_text, "_http_get",
                                             return_value=json.dumps(self._cw_variables).encode()))
        script = ('[PlaySound(key="$alarmenter")]\n[PlaySound(key="$waterbubble_h")]\n'
                  '[PlayMusic(key="$ekg_loop")]')
        self.enterContext(patch.object(fetch_assets, "fetch_event_scripts",
                                       return_value=({"level_act25side_st01.txt": script}, [])))
        self.enterContext(patch.object(fetch_assets, "fetch_meta", return_value=({}, {})))
        self.enterContext(patch.object(fetch_assets, "all_backgrounds", return_value=[]))
        self.enterContext(patch.object(fetch_assets, "all_images", return_value=[]))
        self.enterContext(patch.object(fetch_assets, "log"))
        downloads = self.enterContext(patch.object(fetch_assets, "run_downloads", return_value={}))

        def plan(*args):
            downloads.reset_mock()
            self.assertEqual(fetch_assets.main(list(args)), 0)
            needs = [n for call in downloads.call_args_list for n in call.args[1]]
            for need in needs:
                self.assertEqual(need.urls, [fetch_assets.CDN + "/" + need.local])
            return [n.local for n in needs]

        return plan, get, story / "story_variables.json"

    def test_event_first_install_resolves_music_and_sounds_without_index(self):
        plan, get, table = self._audio_cli()
        with patch.object(fetch_assets.Indexes, "build", side_effect=AssertionError("不需要音频索引")):
            self.assertCountEqual(plan("--event", "act25side"), self._cw_audio)
        get.assert_called_once()
        self.assertTrue(get.call_args.args[0].endswith("/story_variables.json"))
        self.assertEqual(json.loads(table.read_bytes()), self._cw_variables)

    def test_event_prefers_variables_to_ambiguous_cached_suffixes(self):
        plan, get, table = self._audio_cli()
        table.parent.mkdir()
        table.write_text(json.dumps(self._cw_variables), encoding="utf-8")
        idx = fetch_assets.Indexes(None)
        idx.ver = 368
        idx.sound["p_atk_waterbubble_h"] = fetch_assets.AUDIO_ROOT + "player/p_atk/p_atk_waterbubble_h"
        idx.music["m_avg_ekg_loop"] = fetch_assets.AUDIO_ROOT + "music/avg/m_avg_ekg_loop"
        idx.save()
        self.assertCountEqual(plan("--event", "act25side"), self._cw_audio)
        get.assert_not_called()

    def test_all_first_install_keeps_variable_paths_outside_default_audio_dirs(self):
        plan, get, table = self._audio_cli()
        with patch.object(fetch_assets.Http, "get_json", return_value=[{"id": 368}]), \
             patch.object(fetch_assets.Http, "manifest_children", return_value=[]) as children:
            self.assertCountEqual(plan("--all"), self._cw_audio)
        get.assert_called_once()
        self.assertTrue(table.is_file())
        self.assertFalse(any("/battle" in call.args[1] for call in children.call_args_list))

    def test_all_updates_variables_without_rebuilding_cached_index(self):
        plan, get, table = self._audio_cli()
        table.parent.mkdir()
        table.write_text(json.dumps(self._cw_variables), encoding="utf-8")
        idx = fetch_assets.Indexes(None)
        idx.ver = 368
        idx.sound["d_avg_ekg_loop"] = fetch_assets.AUDIO_ROOT + "dialog/d_avg_ekg_loop"
        idx.music["m_avg_day"] = fetch_assets.AUDIO_ROOT + "music/old/m_avg_day"
        idx.save()
        expected = [*self._cw_audio, "audio/music/old/m_avg_day.mp3"]
        with patch.object(fetch_assets.Indexes, "build", side_effect=AssertionError("应复用已有索引")):
            self.assertCountEqual(plan("--all"), expected)
            # 同名不同目录的两份音乐必须保留，同一路径的重复别名只能下载一次。
            newer = {**self._cw_variables, "day": "sound_beta_2/music/new/m_avg_day",
                     "old": "sound_beta_2/music/old/m_avg_day"}
            table.write_text(json.dumps(newer), encoding="utf-8")
            self.assertCountEqual(plan("--all"), [*expected, "audio/music/new/m_avg_day.mp3"])
        get.assert_not_called()

    def test_audio_manifest_validates_local_paths_and_escapes_url_components(self):
        table = {"event": "Sound_Beta_2/CustomSE/act24side#retro/impact",
                 "walk": "Sound_Beta_2/AVG/d_avg_walk_Kal'tsit_loop"}
        bad = ["", "http://bad", "a/a.mp3", "a/../../x", "a/CON", "a/b?x", "a/b#c",
               "a/%2e%2e/x", "a/ab:c", "a/b\\c", "bad#dir/file", "bad//file", "a/K"]
        table.update({f"bad{i}": "sound_beta_2/" + path for i, path in enumerate(bad)})
        table.update({1: "sound_beta_2/avg/name", "flag": False, "number": 12})
        idx = fetch_assets.Indexes(None)
        idx.sound["bad"] = fetch_assets.AUDIO_ROOT + "avg/../out"
        idx.music["walk"] = fetch_assets.AUDIO_ROOT + "AVG/D_AVG_WALK_KAL'TSIT_LOOP"
        rows = fetch_assets.all_audio(idx, table) + fetch_assets.all_music(idx, table)
        self.assertEqual({n.local: n.urls[0].removeprefix(fetch_assets.CDN + "/") for n in rows}, {
            "audio/customse/act24side#retro/impact.mp3": "audio/customse/act24side%23retro/impact.mp3",
            "audio/avg/d_avg_walk_kal'tsit_loop.mp3": "audio/avg/d_avg_walk_kal%27tsit_loop.mp3",
        })
        self.assertEqual(len(rows), 2)

    def test_story_table_refresh_preserves_valid_local_copy_on_failure(self):
        plan, get, table = self._audio_cli()
        table.parent.mkdir()
        table.write_bytes(b"broken")
        idx = fetch_assets.Indexes(None)
        idx.ver = 368
        idx.sound["b_ui_alarmenter"] = fetch_assets.AUDIO_ROOT + "battle/b_ui/b_ui_alarmenter"
        idx.save()
        self.assertCountEqual(plan("--all"), self._cw_audio)
        get.assert_called_once()
        table.write_text(json.dumps(self._cw_variables), encoding="utf-8-sig")
        original = table.read_bytes()
        get.reset_mock()
        get.return_value = b'{"irrelevant":123}'
        with patch.object(fetch_story_text, "scene_assets", return_value={}):
            self.assertEqual(fetch_story_text.main([]), 0)
        self.assertTrue(get.called)
        self.assertEqual(table.read_bytes(), original)
        get.reset_mock()
        self.assertCountEqual(plan("--all"), self._cw_audio)
        get.assert_not_called()

    def test_audio_bootstrap_rechecks_old_and_changed_story_tables_once(self):
        table = self.base / "story" / "story_variables.json"
        table.parent.mkdir()
        table.write_text(json.dumps(self._cw_variables), encoding="utf-8-sig")
        runner = bootstrap.Runner(SimpleNamespace(force_steps=set(), retries=0))
        state = {"steps": {k: {"done": True} for k in ("story", "assets", "simdata", "reading")}}
        with patch.object(bootstrap, "DATA", self.base), patch.object(bootstrap, "save_state"), \
                patch.object(bootstrap, "disk_free", return_value=-1), patch.object(runner, "echo"), \
                patch.object(runner, "run_cmd", return_value=(0, "")) as cmd:
            for name in state["steps"]:
                step = bootstrap.Step(name, name, [["test", name]])
                self.assertTrue(runner.run_step(step, 1, 1, state))
                self.assertTrue(runner.run_step(step, 1, 1, state))
            self.assertEqual([c.args[0][-1] for c in cmd.call_args_list], ["story", "assets", "simdata"])
            table.write_text(json.dumps({**self._cw_variables, "more": "sound_beta_2/avg/new"}), encoding="utf-8")
            for name in state["steps"]:
                ready, _ = runner.step_done_already(bootstrap.Step(name, name, []), state)
                self.assertEqual(ready, name == "reading")

    def test_grid_background_case(self):
        filename = "background/38_g20_skyblue_L1.png"
        with patch.object(build_sim_data, "csv_pairs", return_value={}):
            table = build_sim_data.build_back_map({filename: {"cat": "background"}})
        for key in ("bg_38_g20_skyblue_l1", "38_g20_skyblue_L1"):
            self.assertEqual(table[key], "/assets/" + filename)

    def test_reading_flow(self):
        for folder in ("terrastory", "pipeline"):
            (self.base / folder).mkdir()
            (self.base / folder / "__init__.py").touch()
        for path in (ROOT / "terrastory").glob("*.py"):
            shutil.copyfile(path, self.base / "terrastory" / path.name)
        for name in ("bootstrap", "build_search_index", "build_pinyin_index", "fetch_model"):
            shutil.copyfile(ROOT / "pipeline" / (name + ".py"), self.base / "pipeline" / (name + ".py"))
        shutil.copyfile(ROOT / "pipeline/fetch_library.py", self.base / "pipeline/source.py")
        (self.base / "pipeline/fetch_library.py").write_text(FAKE_SOURCE, encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(self.base), "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", CHECK], env=env,
                                cwd=self.base, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("reading-only OK", result.stdout)

    def test_reuse_text_when_upgrading(self):
        entry = {"id": "test"}
        groups = {("reader", "/test.json"): ["test"]}
        args = SimpleNamespace(library_dir=self.base, what="reading", workers=1,
                               limit=0, additions_only=False, force=False)
        fake = {"bundle": "one", "groups": {}, "media": {"story-media": "/table"}}
        responses = {
            "/test.json": b'{"id":"test","lines":[]}',
            "/table": ('"test":"' + "b"*64 + '"').encode(),
            "/assets/story-media/test." + "b"*64 + ".json": b'{"graph":{"id":"test","lines":[]}}',
        }
        def read(url):
            return responses[url.removeprefix(fetch_library.SITE)]
        with patch.object(fetch_library, "parse_bundle_index", return_value=fake), \
                patch.object(fetch_library, "read_catalog", return_value=([entry], {}, groups)), \
                patch.object(fetch_library, "http_get", side_effect=read) as get:
            self.assertEqual(fetch_library.sync(args), 0)
            self.assertEqual(get.call_count, 1)
            self.assertFalse((self.base / "media").exists())
            args.what = "all"
            self.assertEqual(fetch_library.sync(args), 0)
            self.assertEqual(get.call_count, 3)
            self.assertTrue((self.base / "media/test.bbbbbbbb.json").is_file())

    def test_repair_shards_after_interrupted_stage(self):
        from terrastory import library

        root = self.base / "library"
        sid = "ak_test"
        scene = root / "scene/ak_test.json"
        media = root / "media/ak_test.aaaaaaaa.json"
        script = self.base / "story/obt/act/test.txt"
        body = fetch_library.dump({"id": sid, "lines": [{"source": {"asset": "obt/act/test"}}]})
        graph = fetch_library.dump({"graph": {"id": sid, "lines": []}})
        table = {"bundle": "one", "groups": {}, "media": {"story-media": "/index.js"}}
        mapping = {("reader", "/assets/scene.json"): [sid]}
        args = SimpleNamespace(library_dir=root, what="all", workers=1,
                               scene=[], limit=0, additions_only=False, force=False)
        responses = {
            "/index.js": fetch_library.dump({sid: "a" * 64}),
            "/assets/scene.json": body,
            f"/assets/story-media/{sid}.{'a' * 64}.json": graph,
        }
        self.enterContext(patch.multiple(setup.config, DATA=self.base, LIBRARY=root, SCENE=scene.parent,
                                         MEDIA=media.parent, AUDIO=self.base / "audio"))
        self.addCleanup(library.invalidate_library)
        self.enterContext(patch.object(fetch_library, "parse_bundle_index", return_value=table))
        self.enterContext(patch.object(fetch_library, "read_catalog", return_value=([{"id": sid}], {}, mapping)))
        get = self.enterContext(patch.object(fetch_library, "http_get",
                                side_effect=lambda u: responses[u.removeprefix(fetch_library.SITE)]))

        def check(readable, playable):
            library.invalidate_library()
            ch = library.catalog()["categories"][0]["groups"][0]["chapters"][0]
            self.assertEqual(setup.reading_info()["ready"], readable)
            self.assertEqual((ch["hasScene"], ch["hasMedia"]), (readable, playable))
            if shutil.which("node"):
                result = subprocess.check_output(["node", "-e", """
                    const {scenes, media} = require('./desktop/library-index').snapshot(process.argv[1]);
                    console.log(JSON.stringify([scenes.has('ak_test'), media.has('ak_test')]));
                """, str(self.base)], cwd=ROOT)
                self.assertEqual(json.loads(result), [readable, playable])

        self.assertEqual(fetch_library.sync(args), 0)
        self.assertTrue(library.has_unfinished_media())
        check(True, False)  # 全库下载在剧本和演出索引之前停止。
        fetch_library.write(self.base / "sim/sim-data.json", b"{}")
        check(True, False)
        fetch_library.write(script, b"[HEADER()]")
        check(True, True)
        scene.write_bytes(body[:8])
        check(False, False)
        args.scene, args.what = [sid], "reading"
        get.reset_mock()
        self.assertEqual(fetch_library.sync(args), 0)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(scene.read_bytes(), body)
        media.write_bytes(graph[:10])
        check(True, False)
        args.what = "media"
        get.reset_mock()
        self.assertEqual(fetch_library.sync(args), 0)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(media.read_bytes(), graph)
        check(True, True)
        media.unlink()
        real_fetch = fetch_library.fetch_media

        def interrupted(*params):
            real_fetch(*params)
            raise KeyboardInterrupt

        with patch.object(fetch_library, "fetch_media", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            fetch_library.sync(args)
        check(True, False)  # 刚刚写入分片，还没更新校验结果。
        self.assertTrue(library.has_unfinished_media())
        get.reset_mock()
        self.assertEqual(fetch_library.sync(args), 0)
        self.assertEqual(get.call_count, 1)  # 只取索引，复用现有分片。
        self.assertFalse(library.has_unfinished_media())
        check(True, True)
        # 同长度的损坏由重试时的内容核验发现。下载到无效数据时保留旧版。
        media.write_bytes(b"!" * len(graph))
        self.assertEqual(fetch_library.sync(args), 0)
        self.assertEqual(media.read_bytes(), graph)
        args.force = True
        responses[f"/assets/story-media/{sid}.{'a' * 64}.json"] = b'{"graph":null}'
        self.assertEqual(fetch_library.sync(args), 1)
        self.assertEqual(media.read_bytes(), graph)
        (root / "_chapter_files.json").write_bytes(b'{')
        check(True, True)

    def test_bulk_cancel_keeps_old_stage_and_unlocks_only_repaired_chapter(self):
        from io import StringIO
        from terrastory import library

        root = self.base / "library"
        self.enterContext(patch.multiple(setup.config, DATA=self.base, LIBRARY=root, SCENE=root / "scene",
                                         MEDIA=root / "media", AUDIO=self.base / "audio"))
        self.addCleanup(library.invalidate_library)
        ids = ["ak_old", "ak_one", "ak_two"]
        mapping = {("reader", f"/assets/{sid}.json"): [sid] for sid in ids}
        table = {"bundle": "all", "groups": {}, "media": {"story-media": "/index.js"}}
        responses = {"/index.js": fetch_library.dump({sid: "a"*64 for sid in ids})}
        fetch_library.write(self.base / "sim/sim-data.json", b'{"old":true}')
        for sid in ids:
            source = {"asset": "activities/test/" + sid}
            responses[f"/assets/{sid}.json"] = fetch_library.dump({"id": sid, "lines": [{"source": source}]})
            responses[f"/assets/story-media/{sid}.{'a'*64}.json"] = fetch_library.dump({"graph": {"id": sid, "lines": []}})
            fetch_library.write(self.base / "story" / (source["asset"] + ".txt"), b"[HEADER()]")
        fetch_library.write(root / "media/ak_old.aaaaaaaa.json", responses[f"/assets/story-media/ak_old.{'a'*64}.json"])
        args = SimpleNamespace(library_dir=root, what="all", workers=1,
                               scene=[], limit=0, additions_only=False, force=False)
        self.enterContext(patch.object(fetch_library, "parse_bundle_index", return_value=table))
        catalog = [{"id": sid} for sid in ids]
        self.enterContext(patch.object(fetch_library, "read_catalog", return_value=(catalog, {}, mapping)))
        self.enterContext(patch.object(fetch_library, "http_get", side_effect=lambda u: responses[u.removeprefix(fetch_library.SITE)]))
        with patch.dict(os.environ, TS_SETUP_BULK="1"):
            self.assertEqual(fetch_library.sync(args), 0)
        library.invalidate_library()
        self.assertEqual(library.playable_media_ids(), {"ak_old"})
        args.what, args.scene = "media", ["ak_one"]
        fetch_library.write(self.base / "sim/sim-data.json", b'{"new":true}')
        self.assertEqual(fetch_library.sync(args), 0)
        library.invalidate_library()
        self.assertEqual(library.playable_media_ids(), {"ak_old", "ak_one"})
        self.assertTrue(library.has_unfinished_media())
        for success in (False, True):
            proc = SimpleNamespace(stdout=StringIO(""), wait=lambda: 0)
            with patch.object(setup, "_popen", return_value=proc) as popen, \
                    patch.object(setup, "assets_ready", return_value=success), \
                    patch.object(setup, "assets_bytes", return_value=1):
                if not success:
                    with self.assertRaises(setup._StepFailed):
                        setup._run_bootstrap(setup.Job("core"), "assets")
                    self.assertEqual(library.playable_media_ids(), {"ak_old", "ak_one"})
                else:
                    setup._run_bootstrap(setup.Job("core"), "assets")
            self.assertTrue(popen.call_args.kwargs["bulk"])
        self.assertFalse(library.has_unfinished_media())
        self.assertEqual(library.playable_media_ids(), set(ids))

    def test_malformed_bundle_never_replaces_earlier_chapters(self):
        original = b'{"id":"a","lines":[{"zh":"saved"}]}'
        (self.base / "a.json").write_bytes(original)
        bad = b'{"a":{"id":"a","lines":[]},"b":{"id":"b","lines":null}}'
        with patch.object(fetch_library, "http_get", return_value=bad), self.assertRaises(ValueError):
            fetch_library.fetch_scenes("/bundle.json", "roguelike", ["a", "b"], self.base)
        self.assertEqual((self.base / "a.json").read_bytes(), original)
        self.assertFalse((self.base / "b.json").exists())

    def test_stage_failure_only_reports_current_download(self):
        from io import StringIO
        from terrastory import library

        self.enterContext(patch.multiple(setup.config, DATA=self.base, LIBRARY=self.base, SCENE=self.base / "scene"))
        self.addCleanup(library.invalidate_library)
        fetch_library.write(self.base / "catalog.json", b'[{"id":"ak_test"}]')
        report = self.base / "assets/coverage_scenes.json"
        def coverage(count):
            fetch_library.write(report, fetch_library.dump({"scenes": {"ak_test": {"per_category": {
                "background": {"missing": count}, "expression": {"missing": 1}}}}}))

        def run(step, refresh=False):
            def fake(cmd):
                if refresh and cmd[2].endswith("fetch_assets.py"):
                    coverage(2)
                return SimpleNamespace(stdout=StringIO("ConnectionError"), wait=lambda: int(cmd[2].endswith(step)))
            job = setup.Job("stage", scene_id="ak_test")
            with patch.object(setup, "_popen", side_effect=fake):
                setup._run(job)
            self.assertEqual(job.status, "failed")
            return job.hint

        coverage(17)
        self.assertIn("正文未能保存", run("fetch_library.py"))
        fetch_library.write(setup.config.SCENE / "ak_test.json", b'{"id":"ak_test","lines":[]}')
        self.assertIn("正文仍可阅读", run("fetch_story_text.py"))
        self.assertNotIn("背景 17", run("fetch_assets.py"))
        self.assertIn("背景 2、表情 1", run("fetch_assets.py", refresh=True))

    def test_catalog_repair_keeps_old_files_and_resumes_downloads(self):
        from terrastory import library

        catalog = self.base / "catalog.json"
        revisions = self.base / "_sources.json"
        broken = b'{"broken":'
        catalog.write_bytes(broken)
        revisions.write_bytes(broken)
        untouched = self.base / "scene/old.json"
        untouched.parent.mkdir()
        untouched.write_bytes(b'{"id":"old","lines":[]}')
        rows = [{"id": "old"}, {"id": "new"}]
        groups = {("reader", f"/assets/{sid}.json"): [sid] for sid in ("old", "new")}
        args = SimpleNamespace(library_dir=self.base, what="catalog", workers=1, scene=[],
                               limit=0, additions_only=False, force=False)
        self.enterContext(patch.multiple(setup.config, LIBRARY=self.base, SCENE=untouched.parent))
        self.enterContext(patch.object(fetch_library, "parse_bundle_index",
                                       return_value={"bundle": "v1", "groups": {}, "media": {}}))
        self.addCleanup(library.invalidate_library)
        self.assertFalse(library.has_catalog())
        self.assertEqual(setup.reading_info()["total"], 0)
        with patch.object(fetch_library, "read_catalog", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                fetch_library.sync(args)
        self.assertEqual(catalog.read_bytes(), broken)
        self.assertEqual(list(self.base.glob("*.bak")), [])
        with patch.object(fetch_library, "read_catalog", return_value=(rows, {}, groups)):
            self.assertEqual(fetch_library.sync(args), 0)
        self.assertTrue(library.has_catalog())
        self.assertEqual(next(self.base.glob("catalog.json.*.bak")).read_bytes(), broken)
        self.assertEqual(revisions.read_bytes(), broken)
        args.what, args.scene = "reading", ["new"]
        with patch.object(fetch_library, "http_get", return_value=b'{"id":"new","lines":[]}') as get:
            self.assertEqual(fetch_library.sync(args), 0)
            self.assertEqual(fetch_library.sync(args), 0)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(next(self.base.glob("_sources.json.*.bak")).read_bytes(), broken)
        self.assertEqual(json.loads(revisions.read_bytes()), {"new": "/assets/new.json"})
        self.assertEqual(untouched.read_bytes(), b'{"id":"old","lines":[]}')
        with patch.object(fetch_library, "read_catalog", return_value=(rows[:1], {}, groups)):
            args.what, args.scene = "catalog", []
            with self.assertRaisesRegex(ValueError, "保留现有目录"):
                fetch_library.sync(args)
        self.assertEqual(json.loads(catalog.read_bytes()), rows)

    def test_partial_bootstrap_refreshes_catalog_and_existing_media(self):
        from io import StringIO
        from terrastory import library

        self.enterContext(patch.multiple(setup.config, DATA=self.base, LIBRARY=self.base,
                                         AUDIO=self.base / "audio", MEDIA=self.base / "media", SCENE=self.base / "scene"))
        self.addCleanup(library.invalidate_library)
        catalog = self.base / "catalog.json"
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                old = [{"id": "a"}]
                fetch_library.write(catalog, fetch_library.dump(old))
                library.invalidate_library()
                self.assertFalse(library.entry("b"))
                new_id = "ak_cancel" if cancelled else "ak_fail"
                self.assertNotIn(new_id, library.playable_media_ids())
                job = setup.Job("core", force=True)

                def wait():
                    fetch_library.write(catalog, fetch_library.dump(old + [{"id": "b"}]))
                    fetch_library.write(self.base / "media" / f"{new_id}.001.json", b"{}")
                    job.cancelled = cancelled
                    return 1

                proc = SimpleNamespace(stdout=StringIO("ConnectionError\n"), wait=wait)
                with patch.object(setup, "_popen", return_value=proc):
                    setup._run(job)
                self.assertEqual(job.status, "cancelled" if cancelled else "failed")
                self.assertEqual(setup.reading_info()["total"], 2)
                self.assertEqual(setup.Job("chapter", scene_id="b").selection, ["b"])
                self.assertIn(new_id, library.playable_media_ids())

    def test_status_ignores_scan_that_finished_after_invalidation(self):
        setup.invalidate_status()
        self.addCleanup(setup.invalidate_status)
        scans = []

        def build(light):
            scans.append(light)
            if len(scans) == 1:
                setup.invalidate_status()  # 模拟扫描过程中下载任务结束。
                return {"canBrowse": False}
            return {"canBrowse": True}

        with patch.object(setup, "_build", side_effect=build):
            self.assertTrue(setup.status()["canBrowse"])
            self.assertTrue(setup.status()["canBrowse"])
            self.assertEqual(scans, [False, False])

    def test_entry_requires_complete_catalog(self):
        scene = self.base / "scene"
        scene.mkdir()
        (self.base / "catalog.json").write_text('[{"id":"a"},{"id":"b"}]', encoding="utf-8")
        (scene / "a.json").write_bytes(b"{}")
        (scene / "other.json").write_bytes(b"{}")
        with patch.multiple(setup.config, LIBRARY=self.base, SCENE=scene, DATA=self.base,
                            VOICES=self.base / "voices", ENGINE_ROOT=self.base / "engines"), \
                patch.object(setup, "portrait_coverage", side_effect=AssertionError("启动时不应逐张验证立绘")), \
                patch.object(setup, "model_ready", return_value=False), \
                patch.object(setup, "assets_bytes", side_effect=AssertionError("light 探测不应扫描全部素材")):
            self.assertFalse(setup.status(light=True)["canRead"])
            (scene / "b.json").write_bytes(b"{}")
            status = setup.status(light=True)
            self.assertTrue(status["canRead"])
            self.assertFalse(status["ready"])

    def test_scoped_story_and_failed_stage(self):
        from io import StringIO
        from terrastory import library, config
        rows = [{"id": sid, "groupId": group, "categoryTitle": category} for sid, group, category in (
            ("ak_1", "one", "活动"), ("ak_2", "one", "活动"), ("ak_3", "two", "活动"), ("ak_4", "one", "主线"))]
        (self.base / "catalog.json").write_text(json.dumps(rows), encoding="utf-8")
        library.invalidate_library()
        self.addCleanup(library.invalidate_library)
        calls = []
        def fake(cmd):
            calls.append(cmd)
            fail = cmd[2].endswith("fetch_assets.py")
            return SimpleNamespace(stdout=StringIO("选章演出素材尚未补齐" if fail else "ok"), wait=lambda: int(fail))
        with patch.multiple(config, LIBRARY=self.base, SCENE=self.base, MEDIA=self.base, DATA=self.base), \
                patch.object(setup, "_popen", side_effect=fake):
            with self.assertRaises(ValueError):
                setup.Job("chapter", scene_id="unknown")
            self.assertEqual(setup.Job("book", scene_id="ak_2").selection, ["ak_1", "ak_2"])
            job = setup.Job("stage", scene_id="ak_2")
            setup._run(job)
            self.assertEqual(job.status, "failed")
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(cmd[-2:] == ["--scene", "ak_2"] for cmd in calls))
            self.assertIn("--require-complete", calls[-1])
            self.assertIn("--allow-missing-expressions", calls[-1])
            self.assertFalse(any("media" in cmd for cmd in calls))

    def test_optional_expression_switch_survives_existing_install(self):
        for include in (False, True):
            job = setup.Job("core", with_expressions=include)
            self.assertEqual(job.snapshot()["withExpressions"], include)
            with patch.object(setup, "assets_ready", return_value=True), \
                    patch.object(setup, "assets_bytes", return_value=1), \
                    patch.object(setup, "_popen", side_effect=setup._Cancelled()) as start:
                with self.assertRaises(setup._Cancelled):
                    setup._run_bootstrap(job, "assets")
            cmd = start.call_args.args[0]
            self.assertEqual("--with-expressions" in cmd, include)
            if include:
                self.assertEqual(cmd[cmd.index("--force") + 1], "assets,simdata")
        self.assertFalse(setup.Job("reading", with_expressions=True).snapshot()["withExpressions"])

    def test_check_old_stage_reuses_cached_faces_without_downloading(self):
        from PIL import Image
        data = self.base / "data"
        self.enterContext(patch.multiple(setup.config, ROOT=self.base, DATA=data))
        self.enterContext(patch.object(fetch_assets.Http, "fetch", side_effect=AssertionError("不可联网")))
        scene = data / "library/scene"
        assets = data / "assets"
        body = assets / "characters/avg_test"
        faces = self.base / "creations/expressions/characters/avg_test"
        story = data / "story/obt/main"
        for folder in (scene, body, faces, story):
            folder.mkdir(parents=True)
        (scene / "ak_test.json").write_text('{"lines":[{"source":{"asset":"obt/main/test"}}]}', encoding="utf-8")
        (story / "test.txt").write_text('[charslot(name="avg_test#2$1")]\n' * 2, encoding="utf-8")
        with self.assertRaises(ValueError):
            setup.portrait_coverage("../invalid")
        with self.assertRaises(ValueError):
            setup.portrait_coverage("ak_test")
        group = dict(mode="face_overlay", base="avg_test/body", faceRect=dict(x=1, y=1, w=1, h=1))
        variants = [dict(name=str(i) + "$1", face=f"avg_test/{i}$1", group=0) for i in (1, 2)]
        meta = {"avg_test": dict(groups=[group], array=variants)}
        (assets / "character.json").write_text(json.dumps(meta), encoding="utf-8")
        Image.new("RGBA", (4, 4)).save(body / "body.png")
        self.assertEqual(setup.portrait_coverage("ak_test"), {
            "character": {"required": 1, "available": 1, "missing": 0},
            "expression": {"required": 1, "available": 0, "missing": 1},
        })
        Image.new("RGBA", (1, 1)).save(faces / "2$1.png")
        self.assertEqual(setup.portrait_coverage("ak_test")["expression"]["available"], 1)
        self.assertEqual(setup.portrait_coverage()["expression"],
                         {"required": 2, "available": 1, "missing": 1})
        self.assertFalse((body / "2$1.png").exists())

    def test_stage_with_missing_expressions_still_playable(self):
        from io import StringIO
        from terrastory import library

        (self.base / "catalog.json").write_text('[{"id":"ak_face"}]', encoding="utf-8")
        (self.base / "ak_face.json").write_text("{}", encoding="utf-8")
        (self.base / "ak_face.test.json").write_text("{}", encoding="utf-8")
        library.invalidate_library()
        self.addCleanup(library.invalidate_library)
        coverage = {"character": {"required": 1, "available": 1, "missing": 0},
                    "expression": {"required": 2, "available": 1, "missing": 1}}
        with patch.multiple(setup.config, LIBRARY=self.base, SCENE=self.base, MEDIA=self.base, DATA=self.base), \
                patch.object(setup, "portrait_coverage", return_value=coverage), \
                patch.object(setup, "_popen", side_effect=lambda cmd: SimpleNamespace(stdout=StringIO(), wait=lambda: 0)):
            job = setup.Job("stage", scene_id="ak_face")
            setup._run(job)
            self.assertEqual(job.status, "done")
            self.assertIn("1 张表情未下载", job.hint)
            self.assertEqual(job.snapshot()["items"]["stage"]["portraits"], coverage)

    def test_setup_choices(self):
        self.assertEqual(list(setup.Job("reading").items), ["reading", "indexes"])
        self.assertEqual(list(setup.Job("core", force=True).items), ["assets", "indexes"])
        self.assertEqual(list(setup.Job("all").items), ["assets", "indexes", "runtime", "model", "voices"])
        self.assertEqual(list(setup.Job("dub").items), ["runtime", "model", "voices"])
        job = setup.Job("reading")
        job.add_log("空闲磁盘 10 GB\nConnectionError")
        self.assertIn("网络", setup._humanize(job, "reading"))
        step = bootstrap.Step("reading", "", [])
        self.assertEqual(bootstrap.remaining_bytes(step, {"bytes": 400 * bootstrap.MB}), 40 * bootstrap.MB)


if __name__ == "__main__":
    unittest.main()
