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


if __name__ == "__main__":
    unittest.main(verbosity=2)
