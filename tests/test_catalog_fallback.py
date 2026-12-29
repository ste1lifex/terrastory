"""用小型合成表验证备用目录。无需联网，不访问用户的剧情库。"""
import copy
import time
import unittest
from unittest.mock import patch

import requests

from pipeline import catalog_fallback as catalog


def group(gid, *paths, start=1):
    return {
        "id": gid, "entryType": "ACTIVITY", "name": "测试活动", "startTime": start,
        "infoUnlockDatas": [
            {"storyGroup": gid, "storyTxt": path, "storyName": "测试章节",
             "storySort": i, "storyCode": f"T-{i}", "avgTag": "行动前"}
            for i, path in enumerate(paths, 1)
        ],
    }


def scripts(*paths):
    return {p: {"id": p, "disabled": False} for p in paths}


class FallbackTests(unittest.TestCase):
    def test_original_release_dates_for_existing_and_new_episodes(self):
        a, b = "activities/test/a", "activities/test/b"
        event = group("test", a, b, start=1682913600)
        event["remakeStartTime"] = 1716537600
        old = [{"id": "ak_activities_test_a", "groupId": "test"}]
        rows = catalog._review_rows({"test": event})
        merged = catalog._merge(old, rows, scripts(b))
        self.assertEqual([r.get("publishedAt") for r in merged], [1682913600, 1682913600])
        self.assertNotIn("publishedAt", old[0])

    def test_preserves_old_order_languages_and_independent_sections(self):
        a, b = "activities/test/story_a", "activities/test/story_b"
        old = [
            {"id": "module_test", "title_zh": "模组"},
            {"id": "ak_activities_test_story_b", "groupId": "test", "title_en": "Read",
             "availableLanguages": ["zh", "en"], "sequencePosition": 0, "sequenceTotal": 1},
            {"id": "profile_test", "title_zh": "档案"},
        ]
        before = copy.deepcopy(old)
        data = group("test", a, b)
        data["infoUnlockDatas"].reverse()
        rows = catalog._review_rows({"test": data})
        merged = catalog._merge(old, rows, scripts(a, b))
        self.assertEqual(old, before)
        self.assertEqual([r["id"] for r in merged[:3]], [r["id"] for r in old])
        self.assertEqual(merged[1]["title_en"], "Read")
        self.assertEqual(merged[1]["availableLanguages"], ["zh", "en"])
        self.assertEqual(merged[1]["scriptAsset"], b)
        self.assertEqual(merged[1]["sequencePosition"], 1)
        self.assertEqual(merged[1]["sequenceTotal"], 2)
        self.assertEqual(merged[-1]["sequencePosition"], 0)
        self.assertEqual(merged[-1]["tag"], "T-1 · 行动前")
        self.assertEqual(merged[-1]["id"], "ak_activities_test_story_a")
        self.assertEqual(merged[-1]["availableLanguages"], ["zh"])
        self.assertEqual(merged[-1]["sourceProvider"], "gamedata")
        self.assertEqual(catalog._merge(merged, rows, {}), merged)

    def test_skips_missing_disabled_and_pathless_rows(self):
        a, b, c = ("activities/test/" + k for k in ("a", "b", "c"))
        review = group("test", a, b, c, None, "activities/../../x", "activities/test/CON",
                       "activities/test/a.txt", "obt/main/x", "https://other.test/t")
        idx = scripts(a, b)
        idx[b]["disabled"] = True
        merged = catalog._merge([], catalog._review_rows({"test": review}), idx)
        self.assertEqual([r["scriptAsset"] for r in merged], [a])
        self.assertEqual(merged[0]["sequenceTotal"], 1)

    def test_skips_unreleased_nodes_without_replacing_translations(self):
        a, b = "activities/test/a", "activities/test/b"
        review = group("test", a, b)
        old = [{"id": "ak_activities_test_a", "availableLanguages": ["zh", "ja"]}]
        merged = catalog._merge(old, catalog._review_rows({"test": review}), scripts(a))
        self.assertEqual(merged, [dict(old[0], scriptAsset=a)])

    def test_bad_schema_and_ambiguous_ids_are_rejected(self):
        a = "activities/test/a"
        for review in ({}, {"test": []}, {"test": group("mismatch", a)},
                       {"test": group("test", "activities/test/a_b", "activities/test/a/b")}):
            with self.subTest(review=review), self.assertRaises(ValueError):
                catalog._review_rows(review)

    def test_empty_library_uses_secondary_host_and_sorts_events(self):
        a, b = "activities/a/test", "activities/b/test"
        source = {"b": group("b", b, start=50), "a": group("a", a, start=40)}
        with patch.object(catalog, "_table", side_effect=[
                requests.Timeout(), source, scripts(a, b)]) as table:
            merged, name = catalog.merged_catalog([])
        self.assertEqual([r["groupId"] for r in merged], ["a", "b"])
        self.assertEqual(name, "cdn.jsdelivr.net")
        self.assertEqual(len(table.call_args_list), 3)

    def test_unchanged_library_needs_only_one_request(self):
        a = "activities/test/a"
        old = [{"id": "ak_activities_test_a", "title_en": "Demo"}]
        with patch.object(catalog, "_table", return_value={"test": group("test", a)}) as read:
            merged, _ = catalog.merged_catalog(old)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(merged, [dict(old[0], scriptAsset=a)])

    def test_rejects_redirects_html_and_oversized_content(self):
        with patch.object(catalog.requests, "get") as fetch:
            response = fetch.return_value.__enter__.return_value
            response.headers = {}
            for status, chunks in ((302, []), (200, [b"<html>"]), (200, [b"abc", b"def"])):
                response.status_code = status
                response.iter_content.return_value = chunks
                with patch.object(catalog, "_LIMIT", 5), self.assertRaises(ValueError):
                    catalog._table("https://example.invalid/t", time.monotonic() + 1)
            self.assertIs(fetch.call_args.kwargs["allow_redirects"], False)
            self.assertNotEqual(fetch.call_args.kwargs.get("verify"), False)

    def test_network_failure_is_bounded_and_does_not_leak_proxy_urls(self):
        with patch.object(catalog.requests, "get", side_effect=requests.Timeout("secret")) as get:
            with self.assertRaises(ValueError) as failure:
                catalog.merged_catalog([])
            self.assertEqual(get.call_count, 2)
            self.assertNotIn("secret", str(failure.exception))
            self.assertIn("cdn.jsdelivr.net", str(failure.exception))
            self.assertIn("raw.githubusercontent.com", str(failure.exception))
