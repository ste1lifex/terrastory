"""目录快照与切源回归。仅用临时目录与合成的响应。"""
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

import requests
from pipeline import catalog_fallback, fetch_library as fetch, story_fallback
from terrastory import catalog_updates as updates, config, library, setup

SID = "ak_activities_sample_level_sample_st01"
ROW = dict(id=SID, chapterTitle="样例", title_zh="测试", groupId="sample",
           categoryTitle="活动剧情", availableLanguages=["zh", "en"])
PATH = "/assets/ak_sample.json"
SCRIPT = '[HEADER(key="test")]\n[name="测试"]这是示例。\n'


class CatalogUpdateTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dest = root / "user/library"
        self.seed = root / "seed"
        self.enterContext(patch.multiple(config, DATA=self.dest.parent, LIBRARY=self.dest,
                                         SCENE=self.dest/"scene", MEDIA=self.dest/"media"))
        self.enterContext(patch.object(updates, "SNAPSHOT", root / "snapshot.gz"))
        self.enterContext(patch.dict(os.environ, TERRASTORY_STORY_SOURCE="", TS_DISABLE_CATALOG_CHECK=""))
        for name, obj in {
            "_meta.json": dict(fetched_at="2026-01-01T12:00:00", bundle="/assets/index-sample.js", catalog_entries=1),
            "_reading_paths.json": {SID: ["reader", PATH]},
            "catalog.json": [dict(ROW, lines=[{"zh": "私有数据"}], notes="私有数据")],
        }.items():
            fetch.write(self.seed/name, fetch.dump(obj))
        updates.SNAPSHOT.write_bytes(updates.make_snapshot(self.seed))
        self.addCleanup(library.invalidate_library)
        self.addCleanup(updates.invalidate)
        self.addCleanup(setup.invalidate_status)

    def sync(self, what):
        return fetch.sync(SimpleNamespace(what=what, scene=[] if what == "catalog" else [SID],
                          library_dir=self.dest, force=False, additions_only=False, limit=0, workers=1))

    def test_seed_without_download_or_private_fields(self):
        self.assertNotIn("私有数据", gzip.decompress(updates.SNAPSHOT.read_bytes()).decode())
        self.assertEqual(updates.info()["snapshotCount"], 1)
        self.assertFalse(library.has_catalog())
        self.assertTrue(setup.open_snapshot()["builtIn"])
        self.assertEqual(library.entry(SID), ROW)
        self.assertEqual(fetch.cached_paths(self.dest, {SID}), {("reader", PATH): [SID]})

    def test_damaged_seed(self):
        updates.SNAPSHOT.write_bytes(b"bad!")
        self.assertEqual(updates.info()["snapshotCount"], 0)
        with self.assertRaises(ValueError):
            updates.install()
        self.assertFalse(self.dest.exists())

    def test_offline_first_publication_survives_old_catalog_and_refresh(self):
        review = self.seed / "review.json"
        first = 1682913600
        fetch.write(review, fetch.dump({"sample": dict(id="sample", startTime=first,
                    remakeStartTime=1716537600, startShowTime=1685304000, notes="内部字段")}))
        raw = updates.make_snapshot(self.seed, review=review)
        self.assertNotIn("内部字段", gzip.decompress(raw).decode())
        updates.SNAPSHOT.write_bytes(raw)
        self.assertEqual(updates.snapshot()["rows"][0]["publishedAt"], first)
        # 模拟升级前的旧目录。读取时只在内存中合并，显式刷新后持久化。
        old = fetch.dump([ROW])
        fetch.write(self.dest/"catalog.json", old)
        with patch.object(fetch, "http_get", side_effect=AssertionError("离线读取不可联网")):
            group = library.catalog()["categories"][0]["groups"][0]
        self.assertEqual(group["publishedAt"], first)
        self.assertEqual((self.dest/"catalog.json").read_bytes(), old)
        with patch.object(fetch, "_remote", return_value=(
                [dict(ROW)], {}, {}, "/assets/index-new.js", "terra")):
            self.assertEqual(self.sync("catalog"), 0)
        self.assertEqual(json.loads((self.dest/"catalog.json").read_bytes())[0]["publishedAt"], first)

    def test_preserve_dates_for_new_episodes_without_inventing_missing_dates(self):
        first = 1682913600
        rows = [dict(ROW, id="later"), dict(ROW, id="new", groupId="unknown")]
        updates.carry_dates(rows, [dict(ROW, publishedAt=first)])
        self.assertEqual(rows[0]["publishedAt"], first)
        self.assertNotIn("publishedAt", rows[1])
        for bad in [None, True, -1, 0, "1682913600", 1682913600000]:
            self.assertEqual(updates.published_at(bad), 0)

    def test_existing_catalog_wins_and_active_download_blocks_seed(self):
        fetch.write(self.dest/"catalog.json", b'[{"id":"saved"}]')
        updates.install()
        self.assertIsNotNone(library.entry("saved"))
        with patch.object(setup, "_ACTIVE", SimpleNamespace(status="running")):
            with self.assertRaises(ValueError):
                setup.open_snapshot()

    def test_nonblocking_check_does_not_install_or_repeat(self):
        updates.install()
        with patch.object(fetch, "check_updates", return_value={"available": True, "added": 1}) as check:
            first = updates.check()
            self.assertEqual(first["status"], "checking")
            for _ in range(100):
                result = updates.check()
                if result["status"] != "checking":
                    break
                time.sleep(.01)
            self.assertEqual(result["status"], "done")
            self.assertTrue(result["available"])
            self.assertEqual(updates.check()["catalog"]["count"], 1)
            self.assertEqual(check.call_count, 1)

    def test_catalog_timeout_uses_other_source(self):
        updates.install()
        with patch.object(fetch, "parse_bundle_index", side_effect=requests.Timeout), \
                patch.object(catalog_fallback, "merged_catalog", return_value=([ROW, dict(ROW, id="new")], "alt")):
            self.assertEqual(self.sync("catalog"), 0)
        self.assertEqual(updates.info()["source"], "gamedata")
        self.assertEqual(updates.info()["count"], 2)

    def test_offline_catalog_keeps_existing_file(self):
        updates.install()
        raw = (self.dest/"catalog.json").read_bytes()
        with patch.object(fetch, "parse_bundle_index", side_effect=requests.Timeout), \
                patch.object(catalog_fallback, "merged_catalog", side_effect=ValueError):
            self.assertEqual(self.sync("catalog"), 1)
        self.assertEqual((self.dest/"catalog.json").read_bytes(), raw)

    def test_chapter_and_replay_switch_together(self):
        updates.install()
        with patch.object(fetch, "http_get", side_effect=requests.Timeout), \
                patch.object(story_fallback, "load_script", return_value=SCRIPT) as get:
            self.assertEqual(self.sync("reading"), 0)
            self.assertEqual(self.sync("media"), 0)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(library.scene(SID)["sourceProvider"], "gamedata")
        record = library.chapter_files()[SID]
        data = json.loads((config.MEDIA / record["media"]).read_bytes())
        self.assertEqual(data["graph"]["id"], SID)
        self.assertEqual(record["script"], "activities/sample/level_sample_st01")

    def test_stage_can_reuse_existing_backup_text_even_when_primary_is_down(self):
        updates.install()
        with patch.object(story_fallback, "load_script", return_value=SCRIPT), \
                patch.object(fetch, "http_get", side_effect=requests.Timeout):
            self.assertEqual(self.sync("reading"), 0)
        with patch.object(fetch, "http_get", side_effect=AssertionError("不要再联网")):
            self.assertEqual(fetch.sync(SimpleNamespace(what="reading", scene=[SID], library_dir=self.dest,
                             force=False, additions_only=False, limit=0, workers=1, reuse_story=True)), 0)

    def test_fallback_never_downgrades_previously_saved_bilingual_text(self):
        updates.install()
        body = fetch.dump(dict(id=SID, lines=[dict(zh="原文", en="Existing")]))
        fetch.write(config.SCENE/(SID+".json"), body)
        with patch.object(fetch, "http_get", side_effect=requests.Timeout), \
                patch.object(story_fallback, "load_script", side_effect=AssertionError):
            self.assertEqual(self.sync("reading"), 0)
        self.assertEqual((config.SCENE/(SID+".json")).read_bytes(), body)
