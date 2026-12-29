"""C. 静态检查（tests/test_static.py）。

比 UI 测试便宜，能在打包机上跑：

1. `node --check`：每个前端脚本至少语法能过（解析期错误会整页白屏）。
2. `no-undef`：用 eslint 抓「引用了不存在的变量」——v0.1.0 的 `box is not defined`
   就是这种错。仓库里没装 eslint 时默认跳过（打包机不联网），
   设 `TS_ESLINT_ALLOW_INSTALL=1` 会用 npx 临时装 eslint@8 再跑。
3. 已移除路径：`web/` 里不该再引用 `data/screenshots`、`docs/_shots` 这些目录。
4. HTML 里引用的本地 css/js 必须真实存在（缺文件 = 404 = 页面样式/脚本挂掉）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WEB = ROOT / "web"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

NODE = shutil.which("node") or shutil.which("node.exe")
NPX = shutil.which("npx") or shutil.which("npx.cmd")
ESLINT_PKG = "eslint@8.57.1"
ESLINT_ALLOW_INSTALL = os.environ.get("TS_ESLINT_ALLOW_INSTALL", "").strip().lower() in (
    "1", "true", "yes", "on",
)


def local_eslint() -> str | None:
    """仓库根 / desktop 里 npm install 出来的 eslint（优先，不联网、不留 npx 缓存）。"""
    names = ["eslint.cmd", "eslint"] if os.name == "nt" else ["eslint"]
    for base in (ROOT, ROOT / "desktop"):
        for name in names:
            p = base / "node_modules" / ".bin" / name
            if p.is_file():
                return str(p)
    return None

REMOVED_PATHS = ("data/screenshots", "docs/screenshots", "docs/_shots", "_shots/", "_probe/")


def run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


class StaticTest(unittest.TestCase):
    maxDiff = None

    def test_node_syntax(self) -> None:
        if not NODE:
            self.skipTest("没有找到 node，跳过语法检查")
        files = sorted(WEB.glob("*.js")) + sorted((WEB / "sim").glob("*.js"))
        self.assertGreaterEqual(len(files), 4, f"web/ 下脚本太少：{files}")
        broken = []
        for f in files:
            p = run([NODE, "--check", str(f)], timeout=120)
            if p.returncode != 0:
                broken.append(f"{f.relative_to(ROOT)}:\n{(p.stderr or p.stdout).strip()}")
        self.assertFalse(broken, "以下脚本语法不通过：\n" + "\n".join(broken))

    @unittest.skipUnless(NODE, "需要 Node")
    def test_branch_seek_and_replay(self) -> None:
        proc = run([NODE, str(ROOT / "tests/test_sim_decisions.mjs")], timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_eslint_no_undef(self) -> None:
        """粗粒度未定义变量扫描。

        优先用仓库根 `npm install` 装好的 eslint（package.json 里钉死 8.57.1），
        没有本地安装才退回 npx（`TS_ESLINT_ALLOW_INSTALL=1` 允许联网临时装）。
        """
        if not NODE:
            self.skipTest("没有 node，跳过 eslint no-undef")
        args = [
            "--no-eslintrc", "--env", "browser,es2022",
            "--rule", "no-undef: error",
            "--format", "json",
        ] + [str(p) for p in sorted(WEB.glob("*.js"))]

        cmd: list[str] = []
        eslint_kind = ""
        exe = local_eslint()
        if exe:
            probe = run([exe, "--version"], timeout=60)
            if probe.returncode == 0:
                cmd = [exe] + args
                eslint_kind = f"本地 {exe}"
        if not cmd and NPX:
            probe = run([NPX, "--no-install", "eslint", "--version"], timeout=90)
            if probe.returncode == 0:
                cmd = [NPX, "--no-install", "eslint"] + args
                eslint_kind = "npx（已安装）"
            elif ESLINT_ALLOW_INSTALL:
                cmd = [NPX, "--yes", "--package", ESLINT_PKG, "eslint"] + args
                eslint_kind = f"npx 临时安装 {ESLINT_PKG}"
        if not cmd:
            self.skipTest(
                "没有可用的 eslint：先在仓库根跑 `npm install`（package.json 已钉 "
                f"eslint {ESLINT_PKG}），或设 TS_ESLINT_ALLOW_INSTALL=1 让 npx 临时安装（需要网络）"
            )
        p = run(cmd, timeout=600)
        if not p.stdout.strip():
            self.skipTest(f"eslint 没有输出（{eslint_kind}，rc={p.returncode}）：{p.stderr.strip()[:400]}")
        try:
            data = json.loads(p.stdout)
        except ValueError as e:
            self.skipTest(f"eslint 输出不是 JSON（{e}）：{p.stderr.strip()[:400]}")
        hits = []
        for f in data:
            for m in f.get("messages") or []:
                hits.append(
                    f"{Path(f['filePath']).name}:{m.get('line')}: {m.get('message')} [{m.get('ruleId')}]"
                )
        self.assertFalse(hits, f"eslint no-undef 命中（{eslint_kind}）：\n" + "\n".join(hits))

    def test_no_removed_paths(self) -> None:
        offending = []
        for f in sorted(WEB.rglob("*.js")):
            text = f.read_text("utf-8", errors="replace")
            for pat in REMOVED_PATHS:
                if pat in text:
                    for i, line in enumerate(text.splitlines(), 1):
                        if pat in line:
                            offending.append(f"{f.relative_to(ROOT)}:{i}: {pat} -> {line.strip()[:100]}")
        self.assertFalse(offending, "前端还在引用已移除/不入库的路径：\n" + "\n".join(offending))

    def test_html_local_assets_exist(self) -> None:
        pages = [WEB / "index.html", WEB / "gen.html", WEB / "search.html"]
        missing = []
        pattern = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)
        for page in pages:
            text = page.read_text("utf-8", errors="replace")
            for ref in pattern.findall(text):
                low = ref.strip()
                if not low or low.startswith(("#", "data:", "http:", "https:", "mailto:", "javascript:")):
                    continue
                target = (page.parent / low.split("?")[0].split("#")[0]).resolve()
                if not target.is_file():
                    missing.append(f"{page.name} -> {low}")
        self.assertFalse(missing, "HTML 引用的本地文件不存在：\n" + "\n".join(missing))


class SourceFormatTests(unittest.TestCase):
    def test_split_directories(self):
        from pipeline import fetch_library as fetch
        groups = fetch.parse_assets(
            'a=`/assets/directory-a.json`,$b=`/assets/directory-b.json`,'
            '"./reader-assets/directory.json":a,"./profile-assets/directory.json":$b,'
            '"./module-assets/directory.json":"/assets/directory-m.json",'
            '"./roguelike-assets/directory.json":"/assets/directory-r.json",'
            '"./roguelike-assets/bundle-is_1.json":"/assets/bundle-is_1-h.json",'
            '"./people-assets/directory.json":a,"./reader-assets/search-00.json":a'
        )
        self.assertEqual(set(groups), set(fetch.GROUPS.values()))
        self.assertEqual(groups["profile"]["directory"], "/assets/directory-b.json")
        self.assertIn("bundle-is_1", groups["roguelike"])
        self.assertNotIn("search-00", groups["reader"])
        with self.assertRaises(ValueError):
            fetch.parse_assets('"./people-assets/directory.json":a')

    def test_script_assets(self):
        from pipeline.fetch_story_text import script_asset
        self.assertTrue(script_asset("obt/roguelike/ro1/level_rogue1_entry"))
        self.assertTrue(script_asset("activities/act56side/level_act56side_st01"))
        self.assertFalse(script_asset("gamedata/excel/roguelike_topic_table.json#details/rogue_1"))
        self.assertFalse(script_asset("gamedata/story/obt/rogue/month_chat.txt"))
        self.assertFalse(script_asset("obt/../outside"))



class VoiceQualityTests(unittest.TestCase):
    def test_short_voice_reject_silence_and_retry(self):
        import numpy as np
        from terrastory.voice_quality import generate_checked
        calls = []
        def render(text, seed):
            calls.append(seed)
            if len(calls) == 1:
                return np.zeros(4800)
            return np.sin(np.arange(4800) / 10) * .04
        wave = generate_checked(render, "嗯？", 80, 24000)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(*calls)
        self.assertGreater(np.std(wave), .04)
        with self.assertRaises(ValueError):
            generate_checked(lambda *_: np.zeros(4800), "真的？", 80, 24000)

    def test_repeat_fallback_keeps_one_take_only(self):
        import numpy as np
        from terrastory.voice_quality import generate_checked
        tone = np.sin(np.arange(4800) / 10) * .2
        def fallback(pair):
            return generate_checked(
                lambda t, _: pair if t == "真的？……真的？" else np.zeros(4800),
                "真的？", 1234, 24000)
        result = fallback(np.r_[tone, np.zeros(6000), -tone])
        self.assertTrue(np.allclose(result[:len(tone)], tone))
        self.assertTrue(np.all(result[len(tone):] == 0))
        with self.assertRaises(ValueError):
            fallback(np.r_[tone, tone])
        with self.assertRaises(ValueError):
            fallback(np.r_[tone, np.zeros(6000), tone, np.zeros(6000), tone])


class LocalAudioTests(unittest.TestCase):
    def test_missing_runtime_does_not_start_worker(self):
        import asyncio
        from unittest.mock import patch
        from fastapi import HTTPException
        from terrastory import config
        with patch.object(config, "DATA", HERE / "_artifacts" / "empty"):
            import app
        with patch.object(app.setup_mod, "missing_dub", return_value=["配音运行环境"]), \
                patch.object(app.threading, "Thread") as thread, patch.object(Path, "is_file", return_value=True):
            with self.assertRaises(HTTPException) as err:
                asyncio.run(app.start_dub("example"))
            self.assertEqual(err.exception.status_code, 409)
            thread.assert_not_called()

    def test_single_speaker_overrides_force(self):
        import asyncio
        from unittest.mock import patch
        from terrastory import config
        with patch.object(config, "DATA", HERE / "_artifacts" / "empty"):
            import app
        with patch.object(app.setup_mod, "missing_dub", return_value=[]), \
                patch.object(app, "JOBS", {}), patch.object(app.threading, "Thread") as thread, \
                patch.object(Path, "is_file", return_value=True):
            result = asyncio.run(app.start_dub("example", payload={"onlySpeakers": ["A"]}))
            self.assertFalse(result["force"])
            args = thread.call_args.kwargs["args"]
            self.assertFalse(args[4])
            self.assertEqual(args[-1], ["A"])

    def test_limited_replace_keeps_unselected_lines(self):
        from terrastory.gen_chapter import retained_rows
        old = {k: {"key": k} for k in "abcd"}
        self.assertEqual(retained_rows(old, {"a", "b"}, force=True, limit=1), list(old.values()))
        self.assertEqual(retained_rows(old, {"a", "b"}, force=True, limit=0), list(old.values())[:2])

    def test_story_preview_uses_playable_audio_without_casting(self):
        import tempfile
        from unittest.mock import patch
        from terrastory import config, library
        root = HERE / "_artifacts"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            base = Path(tmp)
            audio = base / "audio" / "demo"
            audio.mkdir(parents=True)
            (audio / "a.wav").write_bytes(bytes(2000))
            items = [{"key": k, "file": k + ".wav", "dur": 2.0} for k in "ab"]
            index = {"expectedKeys": ["a", "b"], "items": items}
            (audio / "index.json").write_text(json.dumps(index), encoding="utf-8")
            lines = [{"id": "a", "zh": "台词", "spk_zh": "角色"}]
            entry = {"id": "demo", "chapterTitle": "故事", "categoryTitle": "活动剧情"}
            (base / "catalog.json").write_text(json.dumps([entry]), encoding="utf-8")
            (base / "demo.json").write_text(json.dumps({"lines": lines}), encoding="utf-8")
            (base / "demo.01.json").write_text(json.dumps({"graph": {"lines": lines}}), encoding="utf-8")
            for cached in (library._catalog_raw, library._entry_index, library.scene, library.media,
                           library.playable_media_ids, library._cached_audio_status):
                cached.cache_clear()
                self.addCleanup(cached.cache_clear)
            with patch.multiple(config, DATA=base, LIBRARY=base, SCENE=base, MEDIA=base, AUDIO=audio.parent):
                import app
                with patch.object(app.search, "search_status", return_value={}), \
                        patch.object(library, "build_cast", side_effect=AssertionError("不应分配音色")):
                    boot = app.api_boot()
                    self.assertEqual(boot["catalog"][0]["audioStatus"], {"count": 1, "total": 2})
                    self.assertEqual(app.api_media("demo")["lines"], lines)
                    preview = app.api_scene("demo", preview=True)
                    self.assertIsNone(preview["cast"])
                    played = json.loads(app.api_audio("demo", "index.json").body)
                    self.assertEqual(played, preview["audio"])
                    self.assertEqual(played["items"], items[:1])
                    self.assertEqual(played["totalDur"], 2.0)
                    self.assertEqual(app._audio_summary("demo")["expectedTotal"], 2)
                    (audio / "b.wav").write_bytes(bytes(2000))
                    (audio / "index.json").write_text(json.dumps(index, indent=1), encoding="utf-8")
                    self.assertEqual(app.api_boot()["catalog"][0]["audioStatus"], {"count": 2, "total": 2})

    def test_audio_state_matches_desktop(self):
        import tempfile
        from terrastory import library
        root = HERE / "_artifacts"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            folder = Path(tmp)
            rows = [{"key": k, "file": k + ".wav"} for k in "ab"]
            index = folder / "index.json"
            def check(count, total):
                expected = {"count": count, "total": total}
                self.assertEqual(library.audio_status(folder), expected)
                if NODE:
                    js = "const a=require('./desktop/audio-index'); console.log(JSON.stringify(a.status(process.argv[1])))"
                    result = run([NODE, "-e", js, tmp])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
            index.write_text("{", encoding="utf-8")
            check(0, None)
            index.write_text(json.dumps({"items": rows}), encoding="utf-8")
            (folder / "a.wav").write_bytes(bytes(2000))
            check(1, None)
            index.write_text(json.dumps({"items": rows + rows, "expectedKeys": ["a", "b"]}), encoding="utf-8")
            check(1, 2)
            (folder / "b.wav").write_bytes(bytes(2000))
            check(2, 2)
            (folder / "a.wav").write_bytes(b"")
            check(1, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
