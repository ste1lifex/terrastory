"""A. 后端 API 测试（tests/test_api.py）。

跑法：
    python tests/run_all.py --only api
    python tests/test_api.py                      # 自己起一个后端
    TS_BASE_URL=http://127.0.0.1:7899 python tests/test_api.py   # 打已有后端
    复用后端时，将 TS_PINYIN_INDEX 指向该后端的 pinyin_index.json.gz 可启用拼音校验。

断言的是「用户能感知的契约」，不是实现细节：数据非空、正文干净、拼音兜底、
立绘不猜、缩略图真的是 webp、删除与路径穿越不会误伤仓库。

**不硬编码章节 id**：正常章 / 有配音章 / 无立绘证据章都从 /api/boot + /api/cast
里动态挑（素材重建后不用改测试）；数量阈值也按接口实测值做相对判断。
"""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
import time
import unittest
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import requests

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server as ts_server  # noqa: E402

ROOT = ts_server.ROOT
BASE = os.environ.get("TS_BASE_URL", "").rstrip("/")
_BACKEND: ts_server.Backend | None = None

TIMEOUT = 90
STATE: dict = {}


# ------------------------------------------------------------------ HTTP 小工具
def _get(path: str, **kw):
    kw.setdefault("timeout", TIMEOUT)
    r = requests.get(BASE + path, **kw)
    if r.status_code >= 500:
        raise AssertionError(f"GET {path} -> {r.status_code}\n{r.text[:800]}")
    return r


def _get_json(path: str, **kw) -> dict:
    r = _get(path, **kw)
    if r.status_code != 200:
        raise AssertionError(f"GET {path} -> {r.status_code}\n{r.text[:800]}")
    return r.json()


def _post_json(path: str, body: dict) -> dict:
    r = requests.post(BASE + path, json=body, timeout=TIMEOUT)
    if r.status_code != 200:
        raise AssertionError(f"POST {path} -> {r.status_code}\n{r.text[:800]}")
    return r.json()


def boot() -> dict:
    if "boot" not in STATE:
        STATE["boot"] = _get_json("/api/boot")
    return STATE["boot"]


def entries() -> list[dict]:
    return boot().get("catalog") or []


def cast_of(scene_id: str) -> dict:
    return _post_json("/api/cast/" + quote(scene_id, safe=""), {})


def portrait_of(scene_id: str, speaker: str) -> dict:
    return _get_json(
        f"/api/portrait/{quote(scene_id, safe='')}/{quote(speaker)}"
    )


# ------------------------------------------------------------------ 动态挑章节
def pick_normal() -> dict:
    """优先有演出和立绘的章节。只下载正文时，正文、角色和搜索仍应可用。"""
    if "normal" in STATE:
        return STATE["normal"]
    tried = 0
    fallback = None
    for e in sorted((x for x in entries() if x.get("hasScene")), key=lambda x: not x.get("hasMedia")):
        tried += 1
        if tried > 40:
            break
        c = cast_of(e["id"])
        speakers = [s for s in c.get("speakers") or [] if not s.get("narration")] or (c.get("speakers") or [])
        for s in speakers[:4]:
            pr = portrait_of(e["id"], s["speaker"])
            candidate = {"entry": e, "cast": c, "speaker": s["speaker"], "portrait": pr}
            if fallback is None or (not fallback["portrait"].get("sprite") and pr.get("sprite")):
                fallback = candidate
            if pr.get("thumb"):
                STATE["normal"] = candidate
                return STATE["normal"]
        if fallback and not e.get("hasMedia"):
            break
    if not fallback:
        raise AssertionError("已下载的正文中找不到任何可预览的台词")
    STATE["normal"] = fallback
    return fallback


def pinyin_sample() -> tuple[str, str]:
    """从被测库选样。没有音色包仍可检索章节、角色和说话人。"""
    source = os.environ.get("TS_PINYIN_INDEX")
    if _BACKEND is None and not source:
        raise unittest.SkipTest("复用后端时请用 TS_PINYIN_INDEX 指定对应的拼音索引")
    path = ROOT / "data" / "pinyin_index.json.gz" if _BACKEND else Path(source)
    # 拼音索引和正文索引分开构建。已指定的索引缺失或损坏应报错。
    deadline = time.monotonic() + 15
    while not path.is_file() and time.monotonic() < deadline:
        time.sleep(0.25)
    with gzip.open(path, "rt", encoding="utf-8") as f:
        rows = json.load(f)
    if any(r["text"] == "刻俄柏" for r in rows):
        return "克恩伯", "刻俄柏"
    # 全拼和首字母都能命中，避开多义的拼写，保证首条预期唯一。
    keys = Counter(key for row in rows for key in (row["py"], row["ini"]))
    for row in rows:
        if re.fullmatch(r"[\u3400-\u9fff]+", row["text"]):
            for key in (row["py"], row["ini"]):
                if re.fullmatch(r"[a-z]{3,24}", key) and keys[key] == 1:
                    return key, row["text"]
    raise unittest.SkipTest("拼音索引中没有可唯一匹配的中文词条")


def pick_audio() -> dict:
    """有配音的章：data/audio/<id>/index.json 存在且 index 非空。"""
    if "audio" in STATE:
        return STATE["audio"]
    for e in entries():
        if not e.get("hasAudio"):
            continue
        c = cast_of(e["id"])
        if c.get("audio") and c["audio"].get("count"):
            STATE["audio"] = {"entry": e, "cast": c, "audio": c["audio"]}
            return STATE["audio"]
    if any(e.get("hasAudio") for e in entries()):
        raise AssertionError("目录显示有配音，但没有任何章节提供有效的音频摘要")
    return pick_normal()


def pick_no_evidence() -> dict:
    """无立绘证据章：本章有说话人，但 /api/portrait 给 sprite=None（不猜）。"""
    if "no_evidence" in STATE:
        return STATE["no_evidence"]
    tried = 0
    for e in entries():
        if not e.get("hasScene"):
            continue
        tried += 1
        if tried > 40:
            break
        c = cast_of(e["id"])
        for s in [x for x in c.get("speakers") or [] if not x.get("narration")][:3]:
            pr = portrait_of(e["id"], s["speaker"])
            if pr.get("sprite") is None:
                STATE["no_evidence"] = {"entry": e, "speaker": s["speaker"], "portrait": pr}
                return STATE["no_evidence"]
    entry = pick_normal()["entry"]
    speaker = "不存在的角色_qa"
    return {"entry": entry, "speaker": speaker, "portrait": portrait_of(entry["id"], speaker)}


def audio_snapshot() -> dict[str, tuple[int, int]]:
    """data/audio 的 (size, mtime) 快照，用来证明 DELETE 用例没碰真素材。"""
    d = ROOT / "data" / "audio"
    out: dict[str, tuple[int, int]] = {}
    if not d.is_dir():
        return out
    for p in d.rglob("*"):
        if p.is_file():
            out[p.relative_to(d).as_posix()] = (p.stat().st_size, p.stat().st_mtime_ns)
    return out


# ------------------------------------------------------------------ 生命周期
def _ensure_search_ready(base: str) -> None:
    deadline = time.monotonic() + 180
    last: dict = {}
    while time.monotonic() < deadline:
        try:
            last = requests.get(base + "/api/search/status", timeout=5).json()
            if last.get("ready"):
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.4)
    raise TimeoutError(f"搜索索引 180s 内没有就绪：{last}")


def setUpModule() -> None:  # noqa: N802 —— unittest 约定
    global BASE, _BACKEND
    if not BASE:
        _BACKEND = ts_server.Backend()
        _BACKEND.start()
        BASE = _BACKEND.base_url
    _ensure_search_ready(BASE)


def tearDownModule() -> None:  # noqa: N802
    if _BACKEND is not None:
        _BACKEND.stop()


class ApiTest(unittest.TestCase):
    maxDiff = None

    # -- 健康 / 启动 ----------------------------------------------
    def test_health(self) -> None:
        d = _get_json("/api/health")
        self.assertTrue(d.get("ok"), d)
        b = boot()
        stats = b.get("stats") or {}
        self.assertGreater(d.get("scenes", 0), 0, "一章正文都没有：data/library/scene 没镜像？")
        voices = _get_json("/api/voices")
        self.assertEqual(d["voices"], len(voices["voices"]))
        if not d["voices"]:
            setup = _get_json("/api/setup/status?light=1")
            self.assertFalse(setup["dubReady"])
            self.assertFalse(next(x["ready"] for x in setup["items"] if x["key"] == "voices"))
        self.assertEqual(d.get("scenes"), stats.get("scenes"),
                         "health.scenes 与 boot 目录里的 hasScene 数不一致")
        self.assertGreaterEqual(d.get("media", 0), stats.get("media", 0),
                                "health.media 应该 >= 目录里 hasMedia 的章节数")
        self.assertTrue((d.get("search") or {}).get("ready"), f"搜索索引没就绪：{d.get('search')}")

    def test_boot(self) -> None:
        """uvicorn 也要有 /api/boot（dev-server 有）：统计 + 扁平目录。"""
        r = _get("/api/boot")
        self.assertEqual(r.status_code, 200, f"/api/boot 不可用（{r.status_code}）：{r.text[:400]}")
        d = r.json()
        stats = d.get("stats") or {}
        catalog = d.get("catalog") or []
        self.assertGreater(len(catalog), 0, "boot.catalog 为空")
        self.assertEqual(stats.get("chapters"), len(catalog), "stats.chapters 与 catalog 长度不一致")
        self.assertEqual(stats.get("scenes"), sum(1 for e in catalog if e.get("hasScene")))
        self.assertEqual(stats.get("media"), sum(1 for e in catalog if e.get("hasMedia")))
        self.assertGreater(stats.get("scenes", 0), 0)
        self.assertEqual(stats["dubbed"], sum(bool(e.get("hasAudio")) for e in catalog))
        missing = next((e for e in catalog if not e["hasScene"]), None)
        if missing:
            r = _get("/api/scene/" + quote(missing["id"], safe="") + "?preview=true")
            self.assertEqual(r.status_code, 404, "目录中的未下载章节不应返回空正文冒充本地章节")
        entry = catalog[0]
        for key in ("id", "title", "category", "chapter", "hasMedia", "hasScene", "hasAudio"):
            self.assertIn(key, entry, f"boot.catalog 条目缺 {key}: {entry}")

    # -- 目录 / 章节 ----------------------------------------------
    def test_catalog(self) -> None:
        d = _get_json("/api/catalog")
        cats = d.get("categories") or []
        self.assertGreaterEqual(len(cats), 1, "目录里一个分类都没有")
        n = d.get("chapter_count") or 0
        tree_ids = [ch["id"] for c in cats for g in c["groups"] for ch in g["chapters"]]
        self.assertGreater(n, 0)
        self.assertEqual(len(tree_ids), n, "chapter_count 与树里的章节数不一致")
        self.assertEqual(len(tree_ids), len(set(tree_ids)), "目录里有重复章节 id")
        b = boot()
        self.assertEqual(n, b["stats"]["chapters"], "/api/catalog 与 /api/boot 的章节数不一致")
        # hasScene/hasMedia 是搜索页、演出页、生成页共同依赖的字段
        has_scene = sum(1 for c in cats for g in c["groups"] for ch in g["chapters"] if ch.get("hasScene"))
        has_media = sum(1 for c in cats for g in c["groups"] for ch in g["chapters"] if ch.get("hasMedia"))
        self.assertEqual(has_scene, b["stats"]["scenes"])
        self.assertEqual(has_media, b["stats"]["media"])
        self.assertGreater(has_scene, 0)

    def test_scene_normal(self) -> None:
        item = pick_normal()
        sid = item["entry"]["id"]
        d = _get_json(f"/api/scene/{quote(sid, safe='')}?preview=true")
        self.assertIsNone(d["cast"], "纯阅读不应计算配音计划")
        lines = d.get("lines") or []
        self.assertGreater(len(lines), 0, f"{sid} 的 lines 为空")
        self.assertTrue(d.get("title"), "title 为空")
        self.assertIsInstance(d.get("entry"), dict, "entry 为空（目录里查不到这章？）")
        # 正文必须是干净的：富文本标签该在后端就清掉
        for i, line in enumerate(lines):
            for key in ("zh", "tw", "en", "ja", "ko", "spk_zh", "spk_tw", "spk_en", "spk_ja", "spk_ko"):
                text = line.get(key)
                if not isinstance(text, str):
                    continue
                self.assertNotIn("<color=", text.lower(), f"line[{i}].{key} 残留 <color=：{text[:120]}")
                self.assertNotIn("<p=", text.lower(), f"line[{i}].{key} 残留 <p=：{text[:120]}")
        raw = json.dumps(d, ensure_ascii=False)
        self.assertNotIn("<color=", raw.lower())
        self.assertNotIn("<p=", raw.lower())
        self.assertTrue(any((line.get("zh") or "").strip() for line in lines), "所有台词的 zh 都是空的")

    def test_scene_missing_is_404(self) -> None:
        r = _get("/api/scene/ak_this_scene_does_not_exist_qa")
        self.assertEqual(r.status_code, 404, r.text[:400])
        self.assertIn("error", r.json())

    # -- 配音配置 -------------------------------------------------
    def test_cast(self) -> None:
        item = pick_normal()
        d = item["cast"]
        speakers = d.get("speakers") or []
        options = d.get("voiceOptions") or []
        items = d.get("items") or []
        voices = _get_json("/api/voices").get("voices") or []
        self.assertTrue(speakers, "speakers 为空")
        if voices:
            self.assertGreaterEqual(len(options), min(len(voices), max(10, len(voices) // 2)))
            self.assertTrue({v["id"] for v in options} <= {v["id"] for v in voices})
        else:
            self.assertEqual(d["voiceOptions"], [], "未安装参考音色时不应提供伪造音色")
        self.assertEqual(len(items), d.get("total"), "items 数与 total 不一致")
        self.assertEqual(sum(s.get("count") or 0 for s in speakers), d.get("total"),
                         "各说话人句数之和与 total 不一致")
        option_ids = {v.get("id") for v in options}
        for s in speakers:
            self.assertTrue(s.get("speaker"), s)
            self.assertTrue(s.get("voice"), f"说话人没有 voice：{s}")
            self.assertGreaterEqual(s.get("count") or 0, 1, s)
            if voices:
                self.assertIn(s["voice"], option_ids, f"说话人音色 {s['voice']} 不在 voiceOptions 里")
            self.assertIn("chars", s)
            self.assertIn("voiceCounts", s)
        self.assertEqual(set(d.get("defaultVoices") or {}), {s["speaker"] for s in speakers})

    def test_cast_audio_summary(self) -> None:
        item = pick_audio()
        audio = item["cast"].get("audio")
        if not item["entry"]["hasAudio"]:
            self.assertFalse(item["cast"]["hasAudio"])
            self.assertFalse((audio or {}).get("count"))
            return
        self.assertIsNotNone(audio, f"{item['entry']['id']} 有 index.json 但 cast.audio 为空")
        self.assertGreater(audio.get("count", 0), 0)
        self.assertTrue(audio.get("voices"), "audio.voices 为空")
        self.assertTrue(item["cast"].get("hasAudio"))

    def test_audio_index_endpoint(self) -> None:
        """浏览器模式下 sim-voice.js 要 /api/audio/<scene>/index.json。"""
        item = pick_audio()
        sid = item["entry"]["id"]
        r = _get(f"/api/audio/{quote(sid, safe='')}/index.json")
        if not item["entry"]["hasAudio"]:
            self.assertEqual(r.status_code, 404)
            return
        self.assertEqual(r.status_code, 200, f"index.json 拿不到：{r.status_code} {r.text[:300]}")
        self.assertEqual(r.headers.get("content-type"), "application/json")
        data = r.json()
        self.assertEqual(len(data.get("items") or []), item["audio"]["count"])
        r = _get("/api/audio/ak_no_such_audio_qa/index.json")
        self.assertEqual(r.status_code, 404, f"不存在的 index.json 应该 404：{r.status_code}")

    # -- 搜索 -----------------------------------------------------
    def test_search_basic(self) -> None:
        item = pick_normal()
        query = ""
        for s in item["cast"].get("speakers") or []:
            name = (s.get("speaker") or "").strip()
            if not s.get("narration") and len(name) >= 2:
                query = name
                break
        if not query:
            for line in _get_json("/api/scene/" + quote(item["entry"]["id"], safe="")).get("lines") or []:
                text = (line.get("zh") or "").strip()
                if len(text) >= 2:
                    query = text[:2]
                    break
        if not query:
            self.skipTest("这一章里找不到可搜索的说话人/台词，跳过")
        d = _get_json("/api/search", params={"q": query, "limit": 5})
        self.assertFalse(d.get("building"), "索引意外地处于构建状态")
        results = d.get("results") or []
        self.assertTrue(results, f"搜「{query}」没有结果：{json.dumps(d, ensure_ascii=False)[:600]}")
        self.assertIn(query, json.dumps(results, ensure_ascii=False))
        self.assertTrue(results[0].get("chapterId"))
        self.assertTrue(results[0].get("text"))

    def test_search_pinyin_suggest(self) -> None:
        """优先验证「克恩伯」→「刻俄柏」，单章库改用实际收录的拼音词条。"""
        query, expected = pinyin_sample()
        d = _get_json("/api/search", params={"q": query, "limit": 5})
        suggest = d.get("suggest") or []
        self.assertTrue(suggest, f"「{query}」没有拼音兜底建议")
        self.assertEqual(suggest[0].get("text"), expected,
                         f"「{query}」首条建议应为「{expected}」：{json.dumps(suggest[:3], ensure_ascii=False)}")
        self.assertGreater(suggest[0].get("score") or 0, 0)

    # -- 立绘 -----------------------------------------------------
    def test_portrait_normal(self) -> None:
        item = pick_normal()
        d = item["portrait"]
        if d.get("sprite") is None:
            self.assertEqual(d["scope"], "none")
            self.assertFalse(d["thumb"])
            self.assertIsNone(d["url"])
            return
        self.assertIsNotNone(d.get("sprite"), f"{item['speaker']} 在本章有立绘，不该是 None：{d}")
        self.assertEqual(d.get("scope"), "scene")
        if not _get_json("/api/health")["thumbs"]:
            self.assertFalse(d["thumb"])
            self.assertIsNone(d["url"])
            return
        self.assertTrue(str(d.get("url") or "").startswith("/api/thumb/"))
        self.assertTrue(d.get("thumb"))
        r = _get(d["url"])
        self.assertEqual(r.status_code, 200, r.text[:300])
        self.assertEqual(r.headers.get("content-type"), "image/webp")

    def test_portrait_no_guess(self) -> None:
        """本章没有 speakerArt 证据时返回 sprite=null，不要跨章节猜。"""
        item = pick_no_evidence()
        d = item["portrait"]
        self.assertIsNone(d.get("sprite"), f"没有证据却给了立绘：{d}")
        self.assertEqual(d.get("scope"), "none")
        self.assertFalse(d.get("thumb"))

    def test_thumb_webp(self) -> None:
        item = pick_normal()
        sprite = item["portrait"].get("sprite")
        if not _get_json("/api/health")["thumbs"]:
            self.assertFalse(item["portrait"]["thumb"])
            r = _get(f"/api/thumb/{quote(sprite or 'qa_no_sprite')}")
            self.assertEqual(r.status_code, 404)
            self.assertIn("error", r.json())
            return
        self.assertTrue(sprite, "拿不到 sprite，无法验证缩略图")
        r = _get(f"/api/thumb/{quote(sprite)}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("content-type"), "image/webp")
        self.assertEqual(r.content[:4], b"RIFF", "不是 WebP？")
        self.assertGreater(len(r.content), 1000)

    def test_thumb_rejects_traversal(self) -> None:
        for bad in ("..%2F..%2Fapp.py", "..%5C..%5Capp.py", "..", "a/b"):
            r = _get(f"/api/thumb/{bad}")
            self.assertNotEqual(r.status_code, 200, f"非法立绘 id {bad!r} 居然 200")

    # -- 删除 / 路径穿越 ------------------------------------------
    def test_delete_missing_audio_is_ok(self) -> None:
        before = audio_snapshot()
        r = requests.delete(BASE + "/api/audio/ak_this_chapter_has_no_audio_qa", timeout=TIMEOUT)
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertTrue(d.get("ok"))
        self.assertEqual(d.get("files"), 0)
        self.assertEqual(audio_snapshot(), before, "DELETE 不存在的章节却改动了 data/audio")

    def test_delete_rejects_traversal(self) -> None:
        before = audio_snapshot()
        app_before = (ROOT / "app.py").read_bytes()
        cases = [
            "/api/audio/..%2F..%2Fapp.py",
            "/api/audio/%2E%2E%2F%2E%2E%2Fapp.py",
            "/api/audio/..%5C..%5Capp.py",
        ]
        for path in cases:
            r = requests.delete(BASE + path, timeout=TIMEOUT)
            self.assertNotEqual(r.status_code, 200, f"{path} 返回 200，路径穿越成功了？{r.text[:300]}")
        # 直接打内部的「非法 id」护栏
        r = requests.delete(BASE + "/api/audio/.hidden", timeout=TIMEOUT)
        self.assertEqual(r.status_code, 400, f".hidden 应该 400：{r.status_code} {r.text[:300]}")
        self.assertEqual((ROOT / "app.py").read_bytes(), app_before, "app.py 被改动了！")
        self.assertEqual(audio_snapshot(), before, "DELETE 用例改动了 data/audio（测试不允许删真配音）")

    # -- 非法输入 -------------------------------------------------
    def test_invalid_ids(self) -> None:
        r = _get("/api/portrait/..%2F..%2Fapp.py/x")
        self.assertEqual(r.status_code, 400, f"非法章节 id 应该 400：{r.status_code} {r.text[:300]}")
        r = _get("/api/voices")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], len(r.json()["voices"]))
        self.assertEqual(r.json()["count"], _get_json("/api/health")["voices"])


# ------------------------------------------------------------------ 本地库（不经过后端）
class CharNamesSourceTest(unittest.TestCase):
    """回归：便携包只会下载 ``character_table_cn.json``。

    v0.1.4 的 ``char_names()`` 只认 ``character_table.json``（老开发机手工放的），
    发布版永远拿到空表 → 配音页把「诗怀雅」显示成剧本里的临时称呼「富家女」，
    ``_voice_candidates`` 的编号回退也全废（煌的化名立绘找不到本人）。
    """

    def test_prefers_cn_table(self) -> None:
        import shutil
        import tempfile
        sys.path.insert(0, str(ROOT))
        from terrastory import library

        tmp = Path(tempfile.mkdtemp(prefix="ts_char_table_"))
        old = library.config.LIBRARY
        clears = (library.char_names, library.name_to_char, library._number_index,
                  library.voice_labels, library.voice_catalog)
        try:
            (tmp / "character_table_cn.json").write_text(
                json.dumps({"char_017_huang": {"name": "煌"}},
                           ensure_ascii=False),
                encoding="utf-8",
            )
            library.config.LIBRARY = tmp
            for fn in clears:
                fn.cache_clear()
            self.assertEqual(library.char_names().get("char_017_huang"), "煌")
            self.assertEqual(library.name_to_char().get("煌"), "char_017_huang")
        finally:
            library.config.LIBRARY = old
            for fn in clears:
                fn.cache_clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
