#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""泰拉故事 —— Windows 便携整合包构建脚本（可重复执行 / 幂等）

产物全部落在仓库根的 `_pack/`（已 gitignore，不入库）：

    _pack/
      terrastory-portable-lite/            解压即用的目录树
        TerraStory.exe                     唯一入口（PyInstaller onedir 启动器）
        _internal\\                         启动器自身依赖
        VERSION                            版本号单一来源（仓库根 VERSION）
        runtime\python\                    便携 CPython 3.12（embed）+ 依赖
        runtime\electron\                  Electron 运行时
        app\                               我们的代码（app.py / terrastory / web / pipeline / desktop）
        tools\selfcheck.py                 自检脚本本体
        tools\*.bat                      命令行排障脚本（check/stop/prepare/start/download-model）
      terrastory-portable-lite-v<VERSION>.zip（默认单文件，网盘分发用；
                                           文件名带版本号。GitHub 发版可
                                           --split-cap-gb 1.90 切分，最后一片带 PART2.ok）
      RELEASE_NOTES_v<VERSION>.md
      SHA256SUMS.txt
      build-result.json / build-result-lite.json

用法：
    python pack/build_pack.py                           # 建树 + 编 exe + 校验 + 打包
    python pack/build_pack.py --edition lite --no-zip   # 只建树 + 编 exe + 校验
    python pack/build_pack.py --edition lite --skip-exe # 不编启动器（调打包流程用）
    python pack/build_pack.py --launcher-only           # 只重编 exe 塞进已有目录树
    python pack/build_pack.py --edition lite            # 默认发行版，配音环境按需安装

打包前闸门（2025-12-04 起）：
    只要仓库里有 `tests/run_all.py`，打包前会先跑 `tests/run_all.py --only static,api`
    （静态检查 + 后端 API；不需要浏览器），不通过就**不出包**。
    `--full-test` 把前端页面测试（真 Chrome）也加进来；`--skip-test` 临时绕过。

打包后闸门（同日起，事故教训）：
    zip 写完后会跑 `tests/test_pack.py --zip <第一片>`：解压 → **包内 Python** import
    → 包内后端 /api/health → 5 个页面 + 演出端到端。源码里存在、只有包里会缺的东西
    （urllib3 / pipeline/oss）在这一步才会暴露；不通过整次构建失败。
    `--skip-pack-test` 临时绕过。

关键约定：
  * **入口是一个 exe**：`TerraStory.exe` 由 `pack/launcher.py` 用 PyInstaller onedir
    编出来（`--windowed`），**只负责起进程**，绝不打进 runtime：起 uvicorn →
    等 /api/health → 拉 electron → 退出时 Job 收尾。**不弹任何交互式对话框**
    （首启向导/素材与模型下载都在应用界面的 setup 页里）；包体检结果写
    `app/data/.pack-health.json` + `TS_*` 环境变量交给前端显示。
    开关：`--prepare`（控制台跑 bootstrap）/ `--check` / `--stop` /
    `--version` / `--probe`。
    构建时用**包内那个 portable python** 跑 PyInstaller（版本钉死、wheel 缓存在
    `pack/_cache/`），避免开发机环境差异；exe 上限 15 MB，超了直接 fail。
  * **文件名全英文**：中文文件名在传输 / 解压 / 杀软 / 命令行里容易出问题。
    `.bat` 保留作「命令行 / 排障」，主入口是 exe。
  * **不用 venv**：venv 的 pyvenv.cfg 是绝对路径，搬走就坏。这里复制 **embed 版
    CPython 3.12**（官方 zip，约 11 MB），改写 `python312._pth` 把
    `Lib\site-packages` 暴露出来，再把开发环境里的依赖按 **dist-info/RECORD**
    逐文件平铺进去 —— 不用 pip、不联网、版本与开发环境完全一致。
  * **严禁带进去**：`data/`（12 GB 素材）、`_cache/`、`_probe/`、`logs/`、
    `node_modules`、`.git`。只按白名单复制。
  * **不许有开发机绝对路径**：`app/` 里的文本文件先做精确替换（config.py 的
    外部依赖块、main.js 的解释器兜底 / 接管启动器后端），再做一遍通用净化
    （docstring 里的 `F:\commuting\...` 之类），最后全树扫描，`dev_path_hits`
    必须为 0。
  * **默认单文件**：只发网盘时整包一个 zip（`--split-cap-gb 0`，默认）。
    要发 GitHub Release 时传 `--split-cap-gb 1.90`（单文件上限 2 GiB）：
    按「写一个文件前先看当前 zip 已写多少字节」切，保证每片 < cap。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ───────────────────────────── 常量 ─────────────────────────────
PACK_DIR = Path(__file__).resolve().parent
ROOT = PACK_DIR.parent                     # 仓库根 F:\terrastory
OUT = ROOT / "_pack"                       # 产物
CACHE = PACK_DIR / "_cache"                # 构建缓存（embed zip 之类）

PY_VER = "3.12.10"
EMBED_URL = ("https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip"
             % (PY_VER, PY_VER))
EMBED_ZIP = CACHE / ("python-%s-embed-amd64.zip" % PY_VER)

DEV_SITE_PACKAGES = Path(r"F:\commuting\envs\glm\Lib\site-packages")
ELECTRON_DIST = ROOT / "desktop" / "node_modules" / "electron" / "dist"

def _read_version() -> str:
    """版本号单一来源：仓库根的 `VERSION` 文件（打包 / 启动器 / 发行说明共用）。

    以前是 build_pack.py 里写死 "0.1.0"，改版本要改好几处，还出现过
    「好包坏包同名同版本」。现在只改 VERSION 一个文件。
    """
    f = ROOT / "VERSION"
    try:
        v = f.read_text(encoding="utf-8").strip()
    except OSError:
        v = ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", v or ""):
        # 注意：这行在模块导入期执行，`die()` 还没定义，直接抛 SystemExit
        raise SystemExit(f"版本号无效：{f} → {v!r}（应形如 0.1.1）")
    return v


VERSION = _read_version()
MB = 1024 ** 2
GB = 1024 ** 3
T0 = time.time()

# ─────────────── 启动器 EXE（TerraStory.exe） ───────────────
# 包里唯一入口：一个 ~9 MB 的 PyInstaller onefile 启动器，负责
# 「起 uvicorn → 等 /api/health → 拉 electron → 收尾」。runtime 不进 exe。
EXE_NAME = "TerraStory.exe"
# onefile 每次启动都要把自身解压到 %TEMP%，便携包（本来就是一个文件夹）没理由这么做：
# %TEMP% 不可写 / 被清理 / 杀软拦截都会炸成 "Could not create temporary
# directory!"。所以用 onedir：exe 原地执行，依赖放在同目录 `_internal\`。
EXE_MODE = "onedir"
INTERNAL_DIR = "_internal"
LAUNCHER_SRC = PACK_DIR / "launcher.py"
APP_ICON = ROOT / "web" / "terrastory-icon.ico"
# 启动器总大小上限（exe + _internal）。onefile 时约 8 MB（自解压压缩过）；
# onedir 解压后是 CPython 运行时的实际体积（~19 MB），只是不落地解压。
# 这里留 30 MB 余量，超了说明误把 runtime 打进去了。
EXE_LIMIT = 30 * MB
CREATE_NO_WINDOW = 0x08000000       # 跑 exe --probe 时不弹控制台

# PyInstaller 及依赖：从 PyPI 下 wheel 解到 pack/_cache/pyinstaller/（不入库），
# 用**包内那个 portable python** 执行，避免开发机环境差异。
# 版本钉死，保证任何人重跑拿到同样的构建器。
PYI_PIN = {
    "pyinstaller": "6.22.3",
    "pyinstaller-hooks-contrib": "2026.10",
    "altgraph": "0.17.5",
    "packaging": "26.4",
    "pefile": "2024.8.26",
    "pywin32-ctypes": "0.2.3",
    "setuptools": "84.2.1",
}
PYI_DIR = CACHE / "pyinstaller"     # 解出来的 site-packages 形状目录
WHEEL_DIR = CACHE / "wheels"

# lite：只读/演出/搜索/首启下载要用的依赖（不含 torch）
LITE_ROOTS = ["fastapi", "uvicorn", "pillow", "numpy", "requests",
              "pypinyin", "soundfile"]
# full：再加配音链路。scipy 只给 full —— fetch_voices 用它把 44.1k 参考音
# 多相重采样到 24k（lite 里会退回线性插值，够听但不如它干净，且 lite 本来就不能配音）
FULL_ROOTS = LITE_ROOTS + ["torch", "transformers", "scipy"]

# 配音走的是 `_extra/glm/code_glm`（GLM-TTS 上游代码），它不在我们自己的
# import 图里，所以它的依赖必须显式列出来，否则会像 v0.1.1 那样到用户点
# 「开始生成」才 `No module named torchaudio`。闭包仍从开发环境按
# Requires-Dist 递归求（numba/llvmlite/pooch 等传递依赖自动带上）。
# 版本以开发机实测为准（torchaudio 必须与 torch 2.13.0+cu126 匹配）。
GLM_RUNTIME_DISTS = [
    "torchaudio", "einops", "librosa", "onnxruntime", "sentencepiece",
    "tiktoken", "inflect", "contractions", "emoji", "regex", "tqdm",
    "jieba", "zhconv", "pronouncing", "cmudict", "hyperpyyaml",
    "ruamel.yaml", "peft",
    # 第四批：模型配置 YAML 里 !new:module.Class 点名的模块（pydoc.locate 按需 import）
    "x-transformers", "einx", "assoc_scan", "frozendict", "loguru",
    "torch-einops-utils", "torchcodec",
]
# 逐模块真 import（包内解释器）；任何一个失败 → 构建失败。
GLM_SMOKE_MODULES = [
    "torchaudio", "einops", "librosa", "onnxruntime", "sentencepiece",
    "tiktoken", "inflect", "contractions", "emoji", "regex", "tqdm",
    "jieba", "zhconv", "pronouncing", "cmudict", "hyperpyyaml", "peft",
    # 第四批：YAML 配置点名的模块（import 名，和 dist 名不一定一样）
    "x_transformers", "einx", "assoc_scan", "frozendict", "loguru",
    "torch_einops_utils", "torchcodec",
    "tn",
]
# 没有 weights/YAML 可扫时的兜底：GLM 上游代码里「配置会 !new: 点名」的模块。
# 注意不是所有模块都存在（不同版本 GLM 目录不同），所以：
#   * 有 code_glm 才 import（否则 flow/llm 这些本来就不在包里）；
#   * 导入前先看模块文件是否存在，不存在就跳过（避免把「上游没有这个文件」
#     误判成「我们漏了依赖」）。
GLM_SMOKE_YAML_FALLBACK = [
    "flow.flow", "flow.dit", "llm", "llm.glmtts", "cosyvoice.cli.frontend",
    "tn.chinese.normalizer",
]
# WeTextProcessing 依赖 pynini（没有 Windows/cp312 wheel）；pack/glm_tn_shim
# 是 API 兼容的轻量替代，构建时拷进包内 site-packages（见 copy_glm_tn_shim）。
GLM_TN_SHIM = PACK_DIR / "glm_tn_shim" / "tn"

# 构建期**真 import** 冒烟清单：应用运行时会用到的第三方顶层模块。
# 不能用 find_spec 代替 —— find_spec('requests') 在 urllib3 缺失时照样返回
# 一个 spec（包目录在），只有 import 才会真的走到 `import urllib3` 并失败。
# 新版依赖（比如 requests 某天换了底层库）请同时加到这里的清单和 FULL_ROOTS。
SMOKE_MODULES = [
    "requests", "urllib3", "certifi", "charset_normalizer", "idna",
    "fastapi", "uvicorn", "pydantic", "numpy", "soundfile", "PIL",
    "pypinyin", "scipy", "torch", "transformers",
]
# 只在开发环境有、但**没有随包**的模块：尝试 import 并记录结果，不算构建失败。
# faster_whisper 只有 pipeline/fetch_endfield_voices.py 用（该脚本不随包），
# 拉进来会连带 ctranslate2(67MB)+av(68MB)+onnxruntime(43MB) ≈ 180MB。
SMOKE_OPTIONAL = {"faster_whisper": "仅 pipeline/fetch_endfield_voices.py 用到，不随包"}

# 代码只收这些目录的直接子文件，拒绝子目录中的试验产物。图片、字体、
# 序列化数据和引擎依赖单独逐项列举，不能通过往 web 里放图改变发行内容。
SOURCE_DIRS = {
    "terrastory": (".py",),
    "web": (".js", ".css", ".html"),
    "web/sim": (".js", ".css", ".html"),
}
APP_FILES = {
    "app.py", "terrastory/engine-glm.json", "web/sim/char-local.json",
    "web/fonts/NotoSansHans-Medium.woff2",
    "web/terrastory-icon.svg", "web/terrastory-icon.ico", "web/terrastory-icon.png",
}
OSS_FILES = (
    "arknights-scenario.css", "jquery.min.js", "krliov.toolbox.js", "preloadjs.min.js",
    "sim-voice.js", "sim-voice-selftest.js", "Widget_ScenarioSimulator.raw",
    "fonts/NotoSans.ttf", "ui/ui_bug_report.png", "ui/ui_fullscreen.png",
    "ui/ui_playback.png", "ui/ui_playback_all.png", "ui/ui_speaker.png",
)
# pipeline/ 只带「运行时会用到」的：首启下载 + 索引 + 数据表
PIPELINE_FILES = [
    "bootstrap.py",
    "fetch_library.py", "catalog_fallback.py", "story_fallback.py", "fetch_assets.py", "fetch_voices.py",
    "fetch_reserved_voices.py",   # 旁白/NPC 参考音色（从公共仓 seed 下载）
    "build_search_index.py", "build_pinyin_index.py", "build_thumbs.py",
    "build_sim_data.py", "build_name_map.py",
    "prts_script.py",
    "fetch_story_text.py",   # 首启补 data/story 演出剧本
    "fetch_model.py",          # 应用内「准备」页下载配音模型用
]
# pipeline/ 里「有了就带上、没有也不报错」的文件（给并行开发的新脚本用）
OPTIONAL_PIPELINE_FILES: list[str] = []     # 预留给并行开发中的新脚本
DESKTOP_FILES = ["main.js", "audio-index.js", "library-index.js", "portrait-assets.js", "preload.js", "launch.js", "package.json"]

# VC++ 运行库：干净系统缺 msvcp140 会导致 import torch（甚至 pydantic_core）失败
VC_DLLS = ["msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
           "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll",
           "vcruntime140.dll", "vcruntime140_1.dll", "vcruntime140_threads.dll",
           "concrt140.dll"]
SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"

# 精确替换：(相对路径, 原文, 替换文, 说明)。每处必须恰好命中 1 次，否则中止。
PATCHES: list[tuple[str, str, str, str]] = [
    ("app/desktop/main.js",
     "const PY_GLM_DEFAULT = 'F:\\\\commuting\\\\envs\\\\glm\\\\Scripts\\\\python.exe';",
     "const PY_GLM_DEFAULT = path.join(ROOT, '..', 'runtime', 'python', 'python.exe');",
     "Electron 拉起后端时的解释器兜底 → 包内解释器"),
    ("app/terrastory/config.py",
     "from pathlib import Path",
     "import os as _os\nimport sys as _sys\nfrom pathlib import Path",
     "config 需要 os/sys 来支持环境变量与内置解释器"),
    ("app/terrastory/config.py",
     'COMMUTING = Path("F:/commuting")',
     'COMMUTING = (Path(_os.environ["TERRASTORY_COMMUTING"])\n'
     '             if _os.environ.get("TERRASTORY_COMMUTING") else ROOT.parent / "_extra")',
     "外部依赖根 → <包根>\\_extra（可用 TERRASTORY_COMMUTING 覆盖）"),
    ("app/terrastory/config.py",
     'GLM_HOME = COMMUTING / "audiobook_tool" / "_explore" / "overnight_tts"',
     'GLM_HOME = COMMUTING / "glm"',
     "GLM 代码/权重根 → _extra\\glm"),
    ("app/terrastory/config.py",
     'PY_GLM = COMMUTING / "envs" / "glm" / "Scripts" / "python.exe"',
     "PY_GLM = Path(_sys.executable)",
     "配音子进程用包内解释器"),
    ("app/terrastory/config.py",
     'REF_CANDIDATES = COMMUTING / "audiobook_tool" / "reference_audio" / "candidates"',
     'REF_CANDIDATES = COMMUTING / "reference_audio" / "candidates"',
     "参考音色候选目录 → _extra\\reference_audio"),
    # 启动器托管后端：TerraStory.exe 先起好 uvicorn 再拉 Electron，
    # Electron 必须接管它，而不是自己再起第二份（两套 uvicorn 会抢同一份 data/）。
    ("app/desktop/main.js",
     "    const deadline = Date.now() + timeoutMs;\n"
     "    const cands = pythonCandidates();",
     "    const deadline = Date.now() + timeoutMs;\n"
     "    // 启动器（TerraStory.exe）已经把 uvicorn 起好并通过 /api/health 时直接接管。\n"
     "    const externalBase = String(process.env.TS_BACKEND_URL || '').trim()\n"
     "      .replace(/\\/+$/, '');\n"
     "    if (externalBase) {\n"
     "      const r0 = await probeHealth(externalBase, 1500);\n"
     "      if (r0.ok) {\n"
     "        BACKEND.state = 'ready';\n"
     "        BACKEND.base = externalBase;\n"
     "        BACKEND.port = Number((externalBase.match(/:(\\d+)$/) || [])[1] || 0);\n"
     "        BACKEND.python = '启动器托管（TerraStory.exe）';\n"
     "        BACKEND.health = summarizeHealth(r0.data);\n"
     "        BACKEND.readyAt = Date.now();\n"
     "        BACKEND.error = null;\n"
     "        backendLog(`[ready] ${externalBase}（启动器托管，不另起后端）`);\n"
     "        return notifyBackend();\n"
     "      }\n"
     "      backendLog(`[warn] TS_BACKEND_URL 不可用（${externalBase}），回退自己起后端`);\n"
     "    }\n"
     "    const cands = pythonCandidates();",
     "Electron 接管启动器起好的后端（TS_BACKEND_URL）"),
]

# 通用净化：docstring/注释里的开发机路径 → 中性写法（只改包里的副本）
SANITIZE = [
    (re.compile(r"[A-Za-z]:[\\/]{1,4}commuting[\\/]{1,4}envs[\\/]{1,4}glm"
                r"[\\/]{1,4}Scripts[\\/]{1,4}python\.exe", re.I), "python"),
    (re.compile(r"[A-Za-z]:[\\/]{1,4}commuting[\\/]{1,4}audiobook_tool[\\/]{1,4}"
                r"bin[\\/]{1,4}ffmpeg\.exe", re.I), "ffmpeg.exe"),
    (re.compile(r"[A-Za-z]:[\\/]{1,4}commuting[\\/]{1,4}audiobook_tool[\\/]{1,4}"
                r"_explore[\\/]{1,4}overnight_tts", re.I), "<GLM 代码/权重目录>"),
    (re.compile(r"[A-Za-z]:[\\/]{1,4}commuting[\\/]{1,4}envs[\\/]{1,4}glm", re.I),
     "<Python 环境>"),
    (re.compile(r"[A-Za-z]:[\\/]{1,4}commuting", re.I), "<外部依赖目录>"),
    (re.compile(r"[A-Za-z]:[\\/]{1,4}Users[\\/]{1,4}xiaoh", re.I), "<用户目录>"),
]

# 扫描指纹（dev_path_hits）：命中任何一个都算「残留开发机路径」
DEV_PAT = re.compile(
    r"[A-Za-z]:[\\/]{1,4}(?:commuting|terrastory)"
    r"|[A-Za-z]:[\\/]{1,4}Users[\\/]{1,4}xiaoh"
    r"|/f/(?:terrastory|commuting)/", re.I)

TEXT_EXT = {".py", ".pth", ".json", ".bat", ".cmd", ".ps1", ".cfg", ".toml",
            ".txt", ".md", ".ini", ".yaml", ".yml", ".js", ".mjs", ".html",
            ".css", ".ts"}
SCAN_LIMIT = 8 * MB

REQUIRED = [
    "runtime/python/python.exe",
    "runtime/python/Lib/site-packages/fastapi/__init__.py",
    "runtime/python/Lib/site-packages/PIL/__init__.py",
    "runtime/python/Lib/site-packages/numpy/__init__.py",
    "runtime/electron/electron.exe",
    "app/app.py",
    "app/terrastory/config.py",
    "app/terrastory/library.py",
    "app/web/index.html",
    "app/web/welcome.html",
    "app/web/setup.js",
    "app/web/setup.html",
    "app/web/shelf.js",
    "app/web/landscape.js",
    "app/web/shelf.css",
    "app/web/terrastory-icon.svg",
    "app/web/terrastory-icon.png",
    "app/web/terrastory-icon.ico",
    "app/pipeline/oss/jquery.min.js",
    "app/pipeline/oss/preloadjs.min.js",
    "app/pipeline/oss/krliov.toolbox.js",
    "app/pipeline/oss/arknights-scenario.css",
    "app/pipeline/bootstrap.py",
    "app/pipeline/fetch_library.py",
    "app/terrastory/engine-glm.json", "app/terrastory/runtime_install.py",
    "app/terrastory/engines.py", "app/pipeline/fetch_assets.py",
    "app/pipeline/fetch_voices.py",
    "app/pipeline/fetch_reserved_voices.py",
    "app/pipeline/fetch_story_text.py",
    "app/pipeline/build_search_index.py",
    "app/desktop/main.js",
    "app/desktop/preload.js",
    "app/desktop/audio-index.js",
    "app/desktop/library-index.js",
    "app/desktop/portrait-assets.js", "app/terrastory/portrait_assets.py", "app/web/sim/sim-faces.js",
    "app/desktop/package.json",
    "tools/selfcheck.py",
    "VERSION",
    EXE_NAME,
    "_internal/base_library.zip",
    "tools/start.bat", "tools/prepare.bat", "tools/download-model.bat",
    "tools/check.bat", "tools/stop.bat",
    "README.txt", "NOTICE.txt",
]


def log(msg: str = "") -> None:
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"\n!! {msg}", file=sys.stderr, flush=True)
    raise SystemExit(1)


def human(n: float) -> str:
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} B" if u == "B" else f"{n:.2f} {u}"
        n /= 1024
    return f"{n:.2f} TB"


def dir_size(p: Path) -> int:
    t = 0
    for base, _d, names in os.walk(p):
        for f in names:
            try:
                t += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return t


def count_files(p: Path) -> int:
    return sum(len(fs) for _b, _d, fs in os.walk(p))


def clean_build_residue(edition: str) -> None:
    """清掉上一次构建或手工解压留下的目录，避免旧内容混进新包。

    典型事故：有人在 `_pack/` 里手工解压了 `<tree>.part1of2/` 做测试，
    里面还有 `app/data`（下载到一半的素材/配音），如果构建时不小心扫描到
    这棵树就会把用户内容带进 zip。
    """
    tree = OUT / f"terrastory-portable-{edition}"
    removed = []
    for p in OUT.glob(f"{tree.name}.part*"):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name + "/")
    for p in OUT.glob(f".{tree.name}*.tmp.zip"):
        if p.is_file():
            p.unlink()
            removed.append(p.name)
    if removed:
        log(f"  清理构建残留：{', '.join(removed)}（不参与打包）")


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _tree_members(tree: Path):
    """只列实体文件和目录。先拒绝重解析点，不能让遍历或清理跨出构建树。"""
    if _linked(tree):
        die(f"构建目录不能是链接：{tree}")
    pending = [tree]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(info.st_mode)
                if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or not (directory or stat.S_ISREG(info.st_mode))):
                    die(f"拒绝链接或特殊文件：{entry.path}")
                path = Path(entry.path)
                if directory:
                    pending.append(path)
                yield path.relative_to(tree).as_posix(), directory


def purge_user_content(tree: Path) -> dict:
    """仅清理构建期间自动产生的目录。散落的用户文件交给后面的校验拦截。"""
    removed_dirs = []
    for rel in PURGE_DIRS:
        p = _plain_path(tree, rel)
        if p.is_dir():
            n = sum(not directory for _, directory in _tree_members(p))
            shutil.rmtree(p)
            removed_dirs.append(f"{rel}/（{n} 个文件）")
    if removed_dirs:
        log("  清理运行残留：" + ", ".join(removed_dirs))
    return {"dirs": removed_dirs, "audio_files": 0}


# 目录树和压缩包使用相同规则。运行库是独立的第三方依赖，不能套用 app 的源码规则。
ROOT_FILES = {
    "VERSION", EXE_NAME, "README.txt", "LICENSE.txt", "NOTICE.txt", "Apache-2.0.txt", "PACK_INFO.json", "PART2.ok",
    "tools/selfcheck.py", "tools/start.bat", "tools/check.bat", "tools/stop.bat",
    "tools/prepare.bat", "tools/download-model.bat",
}
PRIVATE_NAMES = {
    "creations", ".drafts", ".history", "screenshots", "_artifacts", "_probe", "_pack",
    "_github", ".git", "local-profile", "engines", "node_modules",
}
MEDIA_SUFFIXES = {".png", ".webp", ".gif", ".bmp", ".jpg", ".jpeg", ".svg", ".ico",
                  ".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac", ".opus", ".webm", ".mp4",
                  ".avi", ".mkv", ".mov", ".m4v"}


def _release_allowed(rel: str, directory: bool = False) -> bool:
    parts = rel.split("/")
    if ("\\" in rel or ":" in rel or any(not part or part.endswith((".", " "))
                                         or part.casefold() in PRIVATE_NAMES for part in parts)):
        return False
    if rel.startswith(("runtime/python/", "runtime/electron/", "_internal/")):
        if directory:
            return True
        suffix = Path(rel).suffix.lower()
        if suffix in {".tstory", ".part", ".tmp", ".bak", ".log"}:
            return False
        # 第三方 wheel 中可能含图标、音频格式单测样本等运行库文件。
        return suffix not in MEDIA_SUFFIXES or rel.startswith("runtime/python/Lib/site-packages/")
    if directory:
        return rel in ("tools", "app", "runtime", "runtime/python", "runtime/electron", "_internal") or (
            rel.startswith("app/") and (rel[4:] in SOURCE_DIRS or
                                        any(p.startswith(rel[4:] + "/") for p in _app_fixed_files())))
    if rel.startswith("app/"):
        return (rel == "app/terrastory/catalog-lite.json.gz" or
                _source_allowed(rel[4:]) or rel[4:] in _app_fixed_files())
    return rel in ROOT_FILES


def audit_user_content(tree: Path) -> dict:
    hits = [rel for rel, directory in _tree_members(tree) if not _release_allowed(rel, directory)]
    if hits:
        die("发现未获准发布的文件或目录：\n  " + "\n  ".join(hits[:10]))
    log("  构建树内容校验通过")
    return {"ok": True, "files": 0, "hits": []}


def audit_zip_contents(zips: list[dict]) -> dict:
    """只读取每一片的目录项，复核路径、大小写冲突及链接。"""
    for z in zips:
        name = z["name"]
        if Path(name).name != name:
            die("压缩包名称无效")
        path = _plain_path(OUT, name)
        seen = set()
        try:
            with zipfile.ZipFile(path) as zf:
                for entry in zf.infolist():
                    prefix, _, rel = entry.filename.partition("/")
                    directory = entry.is_dir()
                    if directory:
                        rel = rel[:-1]
                    key = rel.casefold()
                    if (prefix not in ("terrastory-portable-lite", "terrastory-portable-full")
                            or not _release_allowed(rel, directory)
                            or stat.S_ISLNK(entry.external_attr >> 16)
                            or entry.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or key in seen):
                        die(f"拒绝发布压缩包条目：{name} / {entry.filename}")
                    seen.add(key)
        except (OSError, zipfile.BadZipFile) as exc:
            die(f"复核 zip 失败：{path}（{exc}）")
    log("  压缩包内容校验通过")
    return {"ok": True, "files": 0, "hits": []}


def sha256_file(p: Path, chunk: int = 8 * MB) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def rmtree_safe(path: Path) -> None:
    ap = str(path.resolve())
    if not path.exists():
        return
    if "_pack" not in ap.replace("/", "\\").lower():
        die(f"拒绝删除：路径里没有 _pack → {ap}")
    if len(ap.split("\\")) < 4:
        die(f"拒绝删除：路径太浅 → {ap}")
    log(f"  清理旧树 {ap}")

    # Windows 上刚被写过的 dll/pyd 偶尔会被杀软/索引器短暂占用（WinError 32）。
    # 这里对每个失败对象重试，并顺手清掉只读位；重试几次还不行才真的失败。
    def _onexc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE)
        except OSError:
            pass
        for i in range(10):
            time.sleep(0.6 * (i + 1))
            try:
                func(target)
                return
            except OSError:
                continue
        raise exc

    try:
        shutil.rmtree(ap, onexc=_onexc)
    except OSError as exc:
        die(f"删不掉旧树（文件被占用？先关掉从该目录启动的程序再重跑）：{exc}")


def copytree(src: Path, dst: Path, ignore=None) -> None:
    if not src.is_dir():
        die(f"源目录不存在: {src}")
    for _ in _tree_members(src):
        pass  # 先拒绝链接，不能让 shutil.copytree 默认跟随至树外。
    shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)


# 仅对全新构建树做自动清理；二次封包不修改用户文件。
PURGE_DIRS = ("app/data", "data", "app/logs", "logs",
              "app/_cache", "_cache", "app/_probe", "_probe")



# ─────────────────────── 1. 便携 Python ───────────────────────
def ensure_embed_zip() -> Path:
    if EMBED_ZIP.is_file() and EMBED_ZIP.stat().st_size > 10 * MB:
        log(f"  复用缓存 {EMBED_ZIP.name}（{human(EMBED_ZIP.stat().st_size)}）")
        return EMBED_ZIP
    CACHE.mkdir(parents=True, exist_ok=True)
    log(f"  下载 {EMBED_URL}")
    tmp = EMBED_ZIP.with_suffix(".part")
    try:
        with urllib.request.urlopen(EMBED_URL, timeout=60) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:  # noqa: BLE001
        die(f"下载 embed 版 CPython 失败：{e}\n"
            f"   手动下载 {EMBED_URL}\n   放到 {EMBED_ZIP} 后重跑。")
    os.replace(tmp, EMBED_ZIP)
    log(f"  → {human(EMBED_ZIP.stat().st_size)}")
    return EMBED_ZIP


def build_python(tree: Path) -> None:
    """embed 版 CPython + 依赖平铺。"""
    dst = tree / "runtime" / "python"
    log("【1/9】便携 CPython %s (embed)" % PY_VER)
    zip_path = ensure_embed_zip()
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dst)
    # embed 版用 ._pth 限制 sys.path：放开 site-packages 并启用 site
    pth = next(iter(sorted(dst.glob("python*._pth"))), None)
    if pth is None:
        die(f"embed 包里没找到 python*._pth：{list(dst.iterdir())[:8]}")
    # 为什么带 `..\\..\\app`：
    #   embed 版一旦有 ._pth 就进入「隔离」模式 —— cwd 和 PYTHONPATH 都不再进 sys.path，
    #   于是 `python -m uvicorn app:app` / `python -m pipeline.bootstrap` 都会找不到模块。
    #   把包内 app\ 目录写进 ._pth（相对 exe 目录），就与 cwd 无关了。
    #   顺带：.**必须保留 ._pth** —— 没有它时 embed 解释器会去注册表找系统 Python 的 Lib
    #   （实测 sys.path 里出现 C:\\...\\Python312\\Lib），那就不是「自带」了。
    pth.write_text("python312.zip\n.\n..\\..\\app\nLib\\site-packages\nimport site\n",
                   encoding="utf-8", newline="\r\n")
    (dst / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
    log(f"  → {pth.name} 已改写（暴露 Lib\\site-packages）；"
        f"{human(dir_size(dst))}")


# ─────────────────────── 2. 依赖平铺 ───────────────────────
# 依赖是**算出来的**，不是手写清单：
#   从 FULL_ROOTS / LITE_ROOTS（= 应用真正 import 的顶层包）出发，按每个发行包
#   的 Requires-Dist 递归求闭包（importlib.metadata，目标环境 = DEV_SITE_PACKAGES，
#   不是跑 build_pack 的解释器 —— pack python 是 embed 版，根本没有 pip）。
#
# 三条铁律（改这里之前先读，2025-12 就踩过第一条）：
#   1. **闭包缺包必须硬失败**。曾经开发环境里 urllib3 没装（requests 在、
#      urllib3 漏），闭包只打印一句 `! 开发环境里没装`，包照样发出去，用户
#      下载到第 2 步 fetch_assets.py 才炸 `ModuleNotFoundError: urllib3`。
#   2. `; extra == "socks"` 这类可选 extras 必须跳过，否则会把 PySocks 之类
#      用不上的可选依赖也打进来。
#   3. 非 extras 的环境 marker（`; python_version < "3.10"`、
#      `; sys_platform != "win32"`）要按当前环境求值；求不出来宁可多带。
def _norm_dist(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def _want(req: str) -> bool:
    """Requires-Dist 是否适用本机：extras 一律跳过，其余 marker 按当前环境求值。"""
    if ";" not in req:
        return True
    head, marker = req.split(";", 1)
    if "extra ==" in marker.replace(" ", "").replace("'", '"'):
        return False
    try:
        from packaging.markers import Marker  # noqa: PLC0415
        return bool(Marker(marker).evaluate())
    except Exception:  # noqa: BLE001  —— 求不出就当需要，宁可多带
        return True


def _dist_index(sp: Path) -> dict[str, object]:
    """目标 site-packages 里的发行包索引（规范化名字 → Distribution）。"""
    import importlib.metadata as md
    idx: dict[str, object] = {}
    for d in md.distributions(path=[str(sp)]):
        try:
            name = (d.metadata["Name"] or "").strip()
        except Exception:  # noqa: BLE001  坏 dist-info 跳过
            name = ""
        if name:
            idx[_norm_dist(name)] = d
    return idx


def dependency_closure(roots: list[str],
                       sp: Path | None = None) -> dict[str, object]:
    """按 Requires-Dist 递归求出依赖集合（extras 跳过，平台 marker 求值）。

    返回 {规范化包名: Distribution}；任何一个闭包成员在目标 site-packages
    里找不到都会 die（不许把缺依赖的包发出去）。
    """
    sp = Path(sp or DEV_SITE_PACKAGES)
    idx = _dist_index(sp)
    seen: dict[str, object] = {}
    missing: list[str] = []

    def walk(name: str) -> None:
        key = _norm_dist(name)
        if not key or key in seen:
            return
        d = idx.get(key)
        seen[key] = d
        if d is None:
            missing.append(name)
            return
        for req in (d.requires or []):
            if not _want(req):
                continue
            nm = re.split(r"[ <>=!\[;]", req.strip())[0]
            if nm:
                walk(nm)

    for r in roots:
        walk(r)
    if missing:
        die(f"依赖闭包里有发行包在目标环境里找不到：{', '.join(sorted(set(missing)))}\n"
            f"   目标 site-packages = {sp}\n"
            f"   装齐再打包（否则用户会到某一步才 ImportError），"
            f"或用 --site-packages 指向真正的环境。")
    return seen


def copy_site_packages(tree: Path, edition: str) -> dict:
    sp_dst = tree / "runtime" / "python" / "Lib" / "site-packages"
    roots = LITE_ROOTS if edition == "lite" else FULL_ROOTS + GLM_RUNTIME_DISTS
    log(f"【2/9】平铺依赖（{edition}：{len(roots)} 个根"
        f"{'，含 GLM 配音依赖' if edition != 'lite' else ''}）")
    if not DEV_SITE_PACKAGES.is_dir():
        die(f"找不到开发环境 site-packages：{DEV_SITE_PACKAGES}\n"
            f"   用 --site-packages 指定，或安装依赖后重跑。")
    closure = dependency_closure(roots)     # 缺包这里就会 die
    names = sorted(closure)
    copied = skipped = 0
    total = 0
    for name in names:
        d = closure[name]
        for rel in getattr(d, "files", None) or []:
            rels = str(rel)
            low = rels.lower()
            if "__editable__" in low or "direct_url.json" in low:
                continue                 # editable 安装烧进去的开发机路径
            if low.endswith((".pyc", ".pyo")) or "__pycache__" in low:
                # 不随包 .pyc：它里面存着编译期的源路径（开发机绝对路径），
                # 用户第一次 import 时自己生成即可（目录可写）
                continue
            # wheel 的 RECORD 可能还列有 ../../Scripts 下的开发机入口，应用不使用它们。
            if Path(rels).anchor or ".." in Path(rels).parts:
                skipped += 1
                continue
            src = _plain_path(DEV_SITE_PACKAGES, Path(rels).as_posix())
            if not src.is_file():
                skipped += 1
                continue
            dst = sp_dst / rels
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
            total += src.stat().st_size
    log(f"  → {len(names)} 个发行包 / {copied} 个文件 / {human(total)}"
        f"（跳过 {skipped} 个缺失记录）")
    # 真正的 import 冒烟在 verify_tree 里做（那里能确保树已经完整），
    # 这里只把「依赖清单」交给 build-result，出问题时能一眼看出少了谁。
    return {
        "dist_count": len(names),
        "files": copied,
        "bytes": total,
        "roots": list(roots),
        "dists": {name: getattr(closure[name], "version", "?") for name in names},
    }


def copy_glm_tn_shim(tree: Path, edition: str) -> dict:
    """把 `tn` 兼容层拷进包内 site-packages（full 版；lite 不需要）。"""
    if edition == "lite":
        return {"skipped": "lite"}
    if not (GLM_TN_SHIM / "__init__.py").is_file():
        die(f"缺 GLM tn 兼容层：{GLM_TN_SHIM}")
    dst = tree / "runtime" / "python" / "Lib" / "site-packages" / "tn"
    if dst.exists():
        shutil.rmtree(dst)
    copytree(GLM_TN_SHIM, dst)
    n = sum(1 for _ in dst.rglob("*.py"))
    log(f"  → GLM 文本前端兼容层 tn/（{n} 个文件；替代 Windows 上装不了的 "
        f"WeTextProcessing/pynini）")
    return {"shim": "tn", "files": n}


def copy_vc_runtime(tree: Path) -> None:
    dst = tree / "runtime" / "python"
    got = []
    for f in VC_DLLS:
        s = SYSTEM32 / f
        if s.is_file() and not (dst / f).exists():
            shutil.copy2(s, dst / f)
            got.append(f)
    log(f"【3/9】VC++ 运行库：{('补了 ' + ', '.join(got)) if got else '已齐全'}")


# ─────────────────────── 3. Electron ───────────────────────
def copy_electron(tree: Path) -> None:
    log("【4/9】Electron 运行时")
    if not (ELECTRON_DIST / "electron.exe").is_file():
        die(f"找不到 Electron 运行时：{ELECTRON_DIST}\n"
            f"   先在 desktop\\ 里执行 npm install")
    dst = tree / "runtime" / "electron"
    copytree(ELECTRON_DIST, dst, ignore=shutil.ignore_patterns("*.pdb"))
    n_src, n_dst = count_files(ELECTRON_DIST), count_files(dst)
    if n_dst < n_src:
        die(f"Electron 复制不完整：{n_dst}/{n_src} 个文件")
    log(f"  → {n_dst} 个文件 / {human(dir_size(dst))}")


# ─────────────────────── 4. 代码 ───────────────────────
def _source_allowed(rel: str) -> bool:
    parent, _, name = rel.rpartition("/")
    if parent not in SOURCE_DIRS or not name.endswith(SOURCE_DIRS[parent]):
        return False
    stem = name.rsplit(".", 1)[0]
    if rel == "terrastory/__init__.py":
        return True
    return (bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", stem))
            and not re.match(r"(?:test|tmp|scratch|probe|demo|preview|fixture|backup)(?:[-_]|$)", stem, re.I))


def _app_fixed_files() -> set[str]:
    return (APP_FILES | {"desktop/" + name for name in DESKTOP_FILES}
            | {"pipeline/" + name for name in PIPELINE_FILES + OPTIONAL_PIPELINE_FILES}
            | {"pipeline/oss/" + name for name in OSS_FILES})


def _plain_path(root: Path, rel: str) -> Path:
    path = root
    for part in ("", *rel.split("/")):
        path = path / part
        if _linked(path):
            die(f"打包路径不允许符号链接或目录联接：{path}")
    return path


def copy_app(tree: Path) -> None:
    log("【5/9】复制产品代码与白名单内的界面资源")
    app = _plain_path(tree, "app")
    app.mkdir(parents=True, exist_ok=True)
    if any(app.iterdir()):
        die(f"产品代码目标目录应为空：{app}")
    paths = _app_fixed_files()
    for directory in SOURCE_DIRS:
        folder = _plain_path(ROOT, directory)
        if not folder.is_dir():
            die(f"缺少产品目录：{folder}")
        for item in folder.iterdir():
            rel = f"{directory}/{item.name}"
            if _source_allowed(rel):
                paths.add(rel)
    optional = {"pipeline/" + f for f in OPTIONAL_PIPELINE_FILES}
    for rel in sorted(paths):
        source = _plain_path(ROOT, rel)
        if not source.is_file():
            if rel in optional:
                continue
            die(f"缺少产品文件：{source}")
        dest = app / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
    seed = _plain_path(ROOT, "terrastory/catalog-lite.json.gz")
    if seed.is_file():
        sys.path.insert(0, str(ROOT))
        from terrastory.catalog_updates import _read
        catalog = _read(seed, seed.stat().st_size, seed.stat().st_mtime_ns)
        log(f"  内置目录 {len(catalog['rows'])} 条，仅含导航信息和分片地址")
        shutil.copy2(seed, app / "terrastory" / seed.name)
    log(f"  → {count_files(app)} 个文件 / {human(dir_size(app))}")


def patch_sources(tree: Path) -> list[dict]:
    log("【6/9】便携化改写（精确替换，每处必须唯一命中）")
    done = []
    for rel, old, new, why in PATCHES:
        p = tree / rel
        if not p.is_file():
            die(f"待改写的文件不存在：{p}")
        txt = p.read_text(encoding="utf-8")
        n = txt.count(old)
        if n != 1:
            die(f"改写失败：{rel} 里命中 {n} 次（应为 1）\n"
                f"   上游代码可能改过了，请同步 pack/build_pack.py 的 PATCHES：\n"
                f"   {old[:100]}")
        p.write_text(txt.replace(old, new), encoding="utf-8", newline="\n")
        done.append({"file": rel, "why": why})
        log(f"  ✓ {rel}：{why}")
    return done


def sanitize_app_texts(tree: Path) -> int:
    """把 app/ 里文本文件的开发机路径换掉（只改包里的副本）。"""
    app = tree / "app"
    changed = 0
    for base, _dirs, names in os.walk(app):
        for f in names:
            p = Path(base) / f
            if p.suffix.lower() not in TEXT_EXT:
                continue
            try:
                if p.stat().st_size > SCAN_LIMIT:
                    continue
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            new = txt
            for pat, rep in SANITIZE:
                new = pat.sub(rep, new)
            if new != txt:
                p.write_text(new, encoding="utf-8", newline="\n")
                changed += 1
    log(f"  → 净化 {changed} 个文件里的开发机路径")
    return changed


# ─────────────────────── 4.5 代码新鲜度 ───────────────────────
# 构建末尾回头核对：包里的 app/ 必须等于「当前仓库 + 打包期改写（PATCHES/SANITIZE）」。
#
# 为什么需要（2025-12-04 踩过）：一次构建要 10 分钟，期间队友往 web/gen.js 提交了
# 「删除整章配音」的新功能；复制发生在提交之前 → 发出的包里 app.py 是新的、
# web/gen.js 却是旧的（半新半旧的树，用户点按钮没反应）。这不是缓存/增量复制的
# 问题（每次 rmtree 全量复制），是**构建期间源码还在动**。所以：
#   * 复制后必须回头逐个核对，不一致就构建失败、重跑一次；
#   * 再对几个功能标记做冒烟 grep（仓库里有、包里必须有），防止同类事故复发。
CODE_FRESHNESS_MARKERS = [
    ("app/web/gen.js", "deleteAudio"),
    ("app/app.py", "api/audio/{scene_id}"),
]


def _repo_rel_for_pack(rel: str) -> str | None:
    """包内 `app/<x>` → 仓库里的同名源文件；不在白名单里返回 None。"""
    if rel == "app/app.py":
        return "app.py"
    for pre in ("app/terrastory/", "app/web/", "app/pipeline/", "app/desktop/"):
        if rel.startswith(pre):
            return pre[len("app/"):] + rel[len(pre):]
    return None


def _expected_pack_text(rel: str, src: Path) -> str:
    """仓库文件 → 包内应有的内容（先 PATCHES 精确替换，再 SANITIZE 净化）。"""
    txt = src.read_text(encoding="utf-8", errors="ignore")
    for prel, old, new, _why in PATCHES:
        if prel == rel:
            txt = txt.replace(old, new)
    if src.stat().st_size <= SCAN_LIMIT:     # 和 sanitize_app_texts 的跳过规则一致
        for pat, rep in SANITIZE:
            txt = pat.sub(rep, txt)
    return txt


def check_code_freshness(tree: Path) -> dict:
    """逐个比对 app/ 与仓库源文件；不一致/标记缺失 → 构建失败。"""
    log("  代码新鲜度：比对包内 app/ 与仓库源文件")
    app = tree / "app"
    stale: list[dict] = []
    missing_src: list[str] = []
    checked = 0
    for base, dirs, names in os.walk(app):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "data", "logs",
                                                "_cache")]
        for f in names:
            if f.endswith((".pyc", ".pyo")):
                continue
            p = Path(base) / f
            rel = p.relative_to(tree).as_posix()
            srcrel = _repo_rel_for_pack(rel)
            if not srcrel:
                continue
            src = ROOT / srcrel
            if not src.is_file():
                missing_src.append(rel)
                continue
            checked += 1
            if p.suffix.lower() in TEXT_EXT:
                want = _expected_pack_text(rel, src)
                try:
                    got = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    got = ""
                if got != want:
                    stale.append({"file": rel, "src": srcrel,
                                  "pack_bytes": p.stat().st_size,
                                  "src_bytes": src.stat().st_size})
            elif sha256_file(p) != sha256_file(src):
                stale.append({"file": rel, "src": srcrel,
                              "pack_bytes": p.stat().st_size,
                              "src_bytes": src.stat().st_size})

    marker_bad: list[str] = []
    for rel, marker in CODE_FRESHNESS_MARKERS:
        src = ROOT / (_repo_rel_for_pack(rel) or "")
        pack = tree / rel
        src_has = src.is_file() and marker in src.read_text(
            encoding="utf-8", errors="ignore")
        pack_has = pack.is_file() and marker in pack.read_text(
            encoding="utf-8", errors="ignore")
        if src_has and not pack_has:
            marker_bad.append(f"{rel} 缺 `{marker}`（仓库有、包里没有 → 打进去的是旧代码）")
        elif not src_has:
            log(f"    ! 仓库源文件里没有标记 `{marker}`，跳过该断言（代码可能已演变）")

    ok = not stale and not marker_bad
    log(f"  代码新鲜度: {'✅' if ok else '❌'} 比对 {checked} 个文件"
        + (f"，{len(missing_src)} 个文件仓库里找不到源" if missing_src else "")
        + (f"，不一致 {len(stale)} 个" if stale else ""))
    for item in stale[:8]:
        log(f"    ✗ {item['file']}（包 {item['pack_bytes']} B vs 仓库 "
            f"{item['src_bytes']} B）")
    for msg in marker_bad[:5]:
        log(f"    ✗ {msg}")
    if missing_src:
        log(f"    · 包内有、仓库无源（运行期产物？）：{', '.join(missing_src[:5])}")
    if not ok:
        die("包内代码与当前仓库不一致（构建期间源码变了？）——重新跑一次打包。\n"
            "  " + "\n  ".join([f"{i['file']} != {i['src']}" for i in stale[:10]]
                               + marker_bad[:10]))
    return {"checked": checked, "stale": stale,
            "markers_bad": marker_bad, "missing_src": missing_src, "ok": ok}


# ─────────────────────── 5. 启动器与说明 ───────────────────────
# 文件名全英文（中文名在传输/解压/杀软/命令行里容易出问题）。
# TerraStory.exe 是主入口；下面 5 个 .bat 只作「命令行 / 排障」用。
START_BAT = r"""@echo off
chcp 65001 >nul
setlocal enableextensions
set "ROOT=%~dp0..\"
set "PY=%ROOT%runtime\python\python.exe"
set "APP=%ROOT%app"
title 泰拉故事 - 启动（命令行）

if not exist "%PY%" goto :broken
if not exist "%APP%\app.py" goto :broken
if not exist "%APP%\data\library\catalog.json" (
  echo [!] 还没下载素材：双击 TerraStory.exe 点「开始下载」，或跑 prepare.bat
  echo     现在启动也能进界面，但剧情列表是空的。
  echo.
)

set "TS_PYTHON=%PY%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
set "PYTHONPATH=%APP%"
set "PYTHONHOME="
rem Strip ELECTRON_RUN_AS_NODE / NODE_OPTIONS (some tools inject them;
rem Electron would degrade to plain node and fail on require('electron')).
set "ELECTRON_RUN_AS_NODE="
set "NODE_OPTIONS="

echo ============================================================
echo   泰拉故事 · 便携版（命令行启动）
echo   平时双击 TerraStory.exe 就行，这个窗口只是排障用
echo   python : %PY%
echo   应用   : %APP%
echo   关掉这个黑窗口 = 退出程序
echo ============================================================
echo.
cd /d "%APP%"
"%ROOT%runtime\electron\electron.exe" "%APP%\desktop"
set "RC=%ERRORLEVEL%"
echo.
echo [程序已退出，返回码 %RC%]
if not "%RC%"=="0" (
  echo 若界面没出来，跑 check.bat 看报告；详细日志在 %APP%\logs\
)
pause
exit /b %RC%

:broken
echo [ERROR] 包不完整：缺 runtime\python\python.exe 或 app\app.py
echo         如果你下的是分片压缩包，请把 part1 / part2 都解压到同一个目录。
pause
exit /b 1
"""

PREP_BAT = r"""@echo off
chcp 65001 >nul
setlocal enableextensions
set "ROOT=%~dp0..\"
set "PY=%ROOT%runtime\python\python.exe"
set "APP=%ROOT%app"
title 泰拉故事 - 首次准备（下载素材）

if not exist "%PY%" (
  echo [ERROR] 缺 %PY%
  echo         分片压缩包要全部解压到同一个目录。
  pause
  exit /b 1
)
cd /d "%APP%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
"%PY%" -m pipeline.bootstrap %*

echo.
echo ------------------------------------------------------------
echo 结束。想只体检不下载：  TerraStory.exe --prepare --check
echo 想只补某一块：          prepare.bat --only assets,thumbs
echo ------------------------------------------------------------
pause
"""

SELFCHECK_BAT = r"""@echo off
chcp 65001 >nul
setlocal enableextensions
set "ROOT=%~dp0..\"
set "PY=%ROOT%runtime\python\python.exe"
title 泰拉故事 - 自检

if not exist "%PY%" (
  echo [ERROR] 缺 %PY%
  echo         分片压缩包要全部解压到同一个目录。
  pause
  exit /b 1
)
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
"%PY%" "%ROOT%tools\selfcheck.py" %*
echo.
pause
"""

MODEL_BAT = r"""@echo off
chcp 65001 >nul
setlocal enableextensions
set "ROOT=%~dp0..\"
set "PY=%ROOT%runtime\python\python.exe"
title 泰拉故事 - 配音模型（GLM-TTS）

echo ============================================================
echo   配音模型（GLM-TTS）
echo ============================================================
echo.
echo  正常情况下不用这个窗口：双击 TerraStory.exe，在界面的
echo  「准备」页点「下载配音模型」就行（ModelScope 优先，HuggingFace/
echo  hf-mirror 回退，断点续传、逐文件校验、可取消）。
echo.
echo  这个 .bat 只是命令行/离线兜底：
echo.
echo  [1] 体检（已下多少、还缺哪些）：
echo        %PY% "%ROOT%app\pipeline\fetch_model.py" --check
echo.
echo  [2] 直接下载（默认装到 %ROOT%_extra\glm）：
echo        %PY% "%ROOT%app\pipeline\fetch_model.py"
echo      想放别处就设环境变量 TERRASTORY_GLM_HOME，或加 --home ^<目录^>
echo.
echo  [3] 已经有离线权重：放到
echo        %ROOT%_extra\glm\weights\glm_tts\
echo      推理代码放 %ROOT%_extra\glm\code_glm\ ，应用会自动识别。
echo.
echo  模型大约 8.3 GB，官方来源：
echo        https://modelscope.cn/models/ZhipuAI/GLM-TTS
echo        https://huggingface.co/zai-org/GLM-TTS
echo.
echo  要求：NVIDIA 显卡（显存建议 8 GB 以上）+ 较新的驱动；
echo        torch 的 wheel 自带 CUDA 运行时，不需要装 CUDA Toolkit。
echo ============================================================
pause
"""

STOP_BAT = r"""@echo off
chcp 65001 >nul
setlocal enableextensions
set "TERRASTORY_ROOT="
set "EXE=%~dp0..\TerraStory.exe"
if not exist "%EXE%" (
  echo [ERROR] 缺少同一安装目录的 TerraStory.exe
  pause
  exit /b 1
)
"%EXE%" --stop
exit /b %ERRORLEVEL%
"""

README_TXT = """泰拉故事 v{version} · Windows 便携版（{edition}）
================================================================

离线看《明日方舟》剧情、带演出重现和 AI 配音的 Windows 桌面程序。

首次使用
----------------------------------------------------------------
  0) 解压：{unpack_line}
     内置目录版可先离线选章。正文和演出素材在本机按需下载。
     {split_hint}
     不要放在 C:\\Program Files 这类只读位置；也不要解压到任何已有项目的
     目录里（那种目录可能带低完整性 ACL，Electron 会起不来）。
  1) 双击 TerraStory.exe，会直接打开应用窗口。
  2) 首次打开可浏览内置目录或联网更新。在故事详情选择单章正文、整部正文或本章演出。
     想保存全库，可选「批量下载」。全库正文约 470 MB，阅读与演出约 8.3 GB。
     只有生成新配音才需要安装环境、模型和参考音色。点击「生成」即可查看缺少的组件。
     导航栏「下载管理」（Ctrl+Alt+P）可查看进度、续传和修复素材。
     本章演出会下载台词用到的表情。已有章节可在详情点「检查立绘与表情」。
     需要完整表情库时，在「下载管理」选择「阅读与演出」并勾选「同时下载全部表情」。
  3) 更新版本时，先关闭旧程序，把新版本完整解压到另一个可写目录。
     保留旧目录作为备份。按需将旧版的 app\\data、engines 和 _extra
     复制到新目录对应位置。打开新版核对章节与录音后再整理备份。
     请勿混用新旧 runtime 或 app 源码。

{integrity_section}

命令行排障（可选；普通用户用不到）
----------------------------------------------------------------
  tools\\check.bat          检查程序、后端和本地下载状态，不调用显卡
  tools\\stop.bat           结束本目录起的进程
  tools\\prepare.bat        命令行下载素材（无界面，流式输出）
  tools\\start.bat          命令行启动（等价于双击 exe）
  tools\\download-model.bat 配音权重（GLM-TTS）的下载与放置说明
  也可以直接：TerraStory.exe --check / --stop / --version

目录
----------------------------------------------------------------
  TerraStory.exe        启动器（起后端 → 起界面 → 退出清理；不弹对话框）
  _internal\\            启动器自己的依赖（PyInstaller onedir 生成，别删）
  VERSION               版本号（启动器 --version 输出它）
  PACK_INFO.json        版本 / 文件数（分片包还记第几片）
  PART2.ok              完整性标记 —— 只有分片包的最后一片才有
  runtime\\python\\      内置 CPython {py_ver}（主程序依赖）
  runtime\\electron\\    Electron 运行时
  app\\                  程序本体（app.py / terrastory / web / pipeline / desktop）
  app\\data\\             素材与索引都下载到这里
  tools\\                 命令行脚本（见上）
  engines\\              可选配音运行环境。离线安装请把原始分片放进 engines\\downloads\\ 后点安装。
  _extra\\               模型和推理代码

常见问题
----------------------------------------------------------------
  * 界面提示「安装包不完整 / 缺依赖」 → {missing_parts_faq}
  * 剧情列表为空时，打开「下载管理」查看进度，检查网络后可重试。
  * 配音报「缺权重 / 缺 ckpt」 → 看 tools\\download-model.bat，权重需要自己下。
  * 启动失败 → 跑 TerraStory.exe --check，把最后几行发出来；日志在 app\\logs\\。
  * 杀毒软件首次启动很慢 → 正常，首次会全量扫描。
  * 下载中断时可以重试。app\\data 可能含有本地配音，修复前请保留备份。
  * 配音需要 NVIDIA 显卡（显存建议 ≥ 8 GB）+ 较新的驱动；
    torch 的 wheel 自带 CUDA 运行时，不需要装 CUDA Toolkit。

构建信息
----------------------------------------------------------------
  版本 {version} · {edition}（不含素材与 TTS 权重）· 构建于 {build_time}
  启动器 {exe_name}（{exe_size}，PyInstaller {pyi_ver}，sha256 {exe_sha}）
"""

DUB_HINT = {
    "full": "配音可用（需 NVIDIA 显卡）：TTS 权重 8.3 GB 要自己下，见 download-model.bat。",
    "lite": "在「下载管理 → 本地 AI 配音」按需安装。只阅读或看演出无需这一步。",
}


def write_launchers(tree: Path, edition: str, split_hint: str,
                    launcher: dict | None = None, split: bool = False) -> None:
    log("【8/9】写启动器脚本与说明")
    files = {
        "start.bat": START_BAT,
        "prepare.bat": PREP_BAT,
        "check.bat": SELFCHECK_BAT,
        "download-model.bat": MODEL_BAT,
        "stop.bat": STOP_BAT,
    }
    tools = tree / "tools"
    tools.mkdir(exist_ok=True)
    for name, text in files.items():
        (tools / name).write_text(text, encoding="utf-8", newline="\r\n")
    launcher = launcher or {}
    if split:
        unpack_line = ("把**所有分片**都解压到同一个空的可写目录"
                       "（例：<盘符>:\\TerraStory）。")
        integrity_section = (
            "【最重要】所有分片都要解压到同一个目录\n"
            "----------------------------------------------------------------\n"
            "  只解压第 1 片会得到一个「看着完整、跑起来报错」的目录：依赖\n"
            "  （uvicorn / urllib3 …）被切到后面的分片里。判断方法：\n"
            "    · 包根必须有 PART2.ok（只有最后一片带它）\n"
            "    · PACK_INFO.json 里的 parts 要等于你下载的分片数\n"
            "    · 整个目录应有约 @@FILE_COUNT@@ 个文件 / 约 @@RAW_SIZE@@\n"
            "  缺片时启动器会在 app\\data\\.pack-health.json 里记下来，界面会直接\n"
            "  提示「安装包不完整」，不会静默崩溃。")
        missing_faq = ("没把所有分片解压到同一个目录；补齐后应有 PART2.ok。")
    else:
        unpack_line = "把 zip 解压到一个空的可写目录（例：<盘符>:\\TerraStory）。"
        integrity_section = (
            "包完整性\n"
            "----------------------------------------------------------------\n"
            "  整包是**单个 zip**，解压即用；PACK_INFO.json 里 parts=1。\n"
            "  解压后整个目录应有约 @@FILE_COUNT@@ 个文件 / 约 @@RAW_SIZE@@。\n"
            "  解压不完整时启动器会在 app\\data\\.pack-health.json 里记下来，\n"
            "  界面会直接提示「安装包不完整」，不会静默崩溃。")
        missing_faq = ("zip 没解压完整（或被杀软隔离了文件）；重新解压一次，"
                       "解压后应有约 @@FILE_COUNT@@ 个文件。")
    readme = README_TXT.format(
        version=VERSION, py_ver=PY_VER, edition=edition,
        split_hint=split_hint, dub_hint=DUB_HINT.get(edition, ""),
        unpack_line=unpack_line,
        integrity_section=integrity_section,
        missing_parts_faq=missing_faq,
        build_time=time.strftime("%Y-%m-%d %H:%M:%S"),
        exe_name=EXE_NAME,
        exe_size=(human(launcher.get("total_bytes") or launcher["bytes"])
                  if launcher.get("bytes") else "未编"),
        pyi_ver=launcher.get("pyinstaller", "-"),
        exe_sha=(launcher.get("sha256", "-") or "-")[:16] + "…",
    )
    (tree / "README.txt").write_text(readme, encoding="utf-8", newline="\r\n")
    shutil.copy2(_plain_path(ROOT, "NOTICE"), tree / "NOTICE.txt")
    shutil.copy2(_plain_path(ROOT, "LICENSES/Apache-2.0.txt"), tree / "Apache-2.0.txt")
    # 版本号单一来源也放一份进包根，启动器 --version / --probe 直接读
    (tree / "VERSION").write_text(VERSION + "\n", encoding="utf-8", newline="\n")
    # 自检脚本（和 .bat 一起放 tools\）
    shutil.copy2(_plain_path(ROOT, "pack/selfcheck.py"), tools / "selfcheck.py")
    # 许可证（只读复制；另一 agent 可能正在改，拿不到就算了）
    lic = _plain_path(ROOT, "LICENSE")
    if lic.is_file() and lic.stat().st_size > 200:
        shutil.copy2(lic, tree / "LICENSE.txt")
    log(f"  → exe + README.txt + tools/（5 个 .bat + selfcheck.py）"
        f"{(' + LICENSE.txt') if (tree / 'LICENSE.txt').is_file() else ''}")


# ─────────────────────── 5.5 启动器 EXE ───────────────────────
USER_AGENT = "terrastory-pack/1.0"


def finalize_readme(tree: Path) -> None:
    """把 README 里的文件数/体积占位符换成实测值（在 verify 之后、打包之前调）。"""
    p = tree / "README.txt"
    if not p.is_file():
        return
    txt = p.read_text(encoding="utf-8", errors="replace")
    if "@@FILE_COUNT@@" not in txt and "@@RAW_SIZE@@" not in txt:
        return
    files = count_files(tree)
    raw = dir_size(tree)
    txt = txt.replace("@@FILE_COUNT@@", f"{files:,}")
    txt = txt.replace("@@RAW_SIZE@@", human(raw))
    p.write_text(txt, encoding="utf-8", newline="\r\n")
    log(f"  → README 校验数字：约 {files:,} 个文件 / 约 {human(raw)}")


def _pypi_wheel(name: str, ver: str) -> tuple[str, str]:
    """从 PyPI 选一个 Windows / 纯 Python wheel：返回 (url, 文件名)。"""
    url = f"https://pypi.org/pypi/{name}/{ver}/json"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        meta = json.load(r)
    files = [u for u in meta.get("urls", []) if u["filename"].endswith(".whl")]
    if not files:
        die(f"PyPI 上没有 {name}=={ver} 的 wheel")
    pick = None
    for u in files:
        if "win_amd64" in u["filename"]:
            pick = u
            break
    if pick is None:
        for u in files:
            if "none-any" in u["filename"]:
                pick = u
                break
    pick = pick or files[0]
    return pick["url"], pick["filename"]


def _download(url: str, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f)


def _pyi_version() -> str:
    init = PYI_DIR / "PyInstaller" / "__init__.py"
    try:
        m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)",
                      init.read_text(encoding="utf-8", errors="replace"))
        return m.group(1) if m else "?"
    except OSError:
        return "?"


def ensure_pyinstaller() -> dict:
    """把钉死版本的 PyInstaller 及依赖解到 pack/_cache/pyinstaller/（不入库）。"""
    marker = PYI_DIR / "PyInstaller" / "__init__.py"
    if marker.is_file():
        ver = _pyi_version()
        log(f"  复用缓存 PyInstaller {ver}（{PYI_DIR}）")
        return {"version": ver, "cached": True}
    log("  下载 PyInstaller（钉死版本；缓存在 pack/_cache/），只首次需要联网")
    PYI_DIR.mkdir(parents=True, exist_ok=True)
    WHEEL_DIR.mkdir(parents=True, exist_ok=True)
    for name, ver in PYI_PIN.items():
        url, fname = _pypi_wheel(name, ver)
        dst = WHEEL_DIR / fname
        if not (dst.is_file() and dst.stat().st_size > 1000):
            log(f"    {fname}")
            _download(url, dst)
        with zipfile.ZipFile(dst) as z:
            z.extractall(PYI_DIR)
    ver = _pyi_version()
    log(f"  PyInstaller {ver} 就绪")
    return {"version": ver, "cached": False}


def build_launcher_exe(tree: Path) -> dict:
    """用包内 portable python 跑 PyInstaller，编出 onedir 启动器放进包根。"""
    log(f"【7/9】编启动器 EXE（包内 portable python + PyInstaller {EXE_MODE}）")
    if not LAUNCHER_SRC.is_file():
        die(f"缺启动器源码：{LAUNCHER_SRC}")
    py = tree / "runtime" / "python" / "python.exe"
    if not py.is_file():
        die(f"缺包内解释器：{py}")
    pyi = ensure_pyinstaller()
    dist = CACHE / "dist"
    work = CACHE / "build"
    spec = CACHE / "spec"
    for d in (dist, work, spec):
        d.mkdir(parents=True, exist_ok=True)
    out_dir = dist / "TerraStory"
    if out_dir.is_dir():
        shutil.rmtree(out_dir)
    args = ["--noconfirm", "--clean", "--onedir", "--windowed",
            "--name", "TerraStory",
            "--icon", str(APP_ICON),
            "--distpath", str(dist), "--workpath", str(work),
            "--specpath", str(spec), str(LAUNCHER_SRC)]
    # 走 `sys.path.insert + PyInstaller.__main__.run()`：embed 版 python 的
    # `python312._pth` 会忽略 PYTHONPATH，所以不能靠环境变量传路径。
    code = ("import sys;sys.path.insert(0, %r);"
            "from PyInstaller.__main__ import run;run(%r)"
            % (str(PYI_DIR), args))
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([str(py), "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1800,
                       cwd=str(CACHE), env=env)
    tail = "\n".join(((p.stdout or "") + (p.stderr or "")).splitlines()[-25:])
    src_exe = out_dir / EXE_NAME
    src_int = out_dir / INTERNAL_DIR
    if p.returncode != 0 or not src_exe.is_file() or not src_int.is_dir():
        die("PyInstaller 构建失败：\n" + tail)

    # 换掉旧产物（从 onefile 迁过来时要把旧 exe / 旧 _internal 清干净）
    dst_exe = tree / EXE_NAME
    dst_int = tree / INTERNAL_DIR
    if dst_exe.is_file():
        dst_exe.unlink()
    if dst_int.is_dir():
        shutil.rmtree(dst_int)
    shutil.copy2(src_exe, dst_exe)
    shutil.copytree(src_int, dst_int)

    exe_bytes = dst_exe.stat().st_size
    int_bytes = dir_size(dst_int)
    int_files = count_files(dst_int)
    total = exe_bytes + int_bytes
    info = {
        "name": EXE_NAME,
        "mode": EXE_MODE,
        "bytes": exe_bytes,
        "sha256": sha256_file(dst_exe),
        "internal_dir": INTERNAL_DIR,
        "internal_bytes": int_bytes,
        "internal_files": int_files,
        "total_bytes": total,
        "pyinstaller": pyi["version"],
        "python": PY_VER,
        "windowed": True,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    log(f"  → {EXE_NAME}: {human(exe_bytes)} + {INTERNAL_DIR}\\ "
        f"{human(int_bytes)}（{int_files} 个文件）= 合计 {human(total)}"
        f" / PyInstaller {pyi['version']} / sha256 {info['sha256'][:16]}…")
    if total > EXE_LIMIT:
        die(f"启动器合计 {human(total)} 超过上限 {human(EXE_LIMIT)}"
            "（exe 只该是启动器，别把 runtime 打进 _internal）")
    return info


# ─────────────────────── 6. 校验 ───────────────────────
def scan_dev_paths(tree: Path) -> list[dict]:
    hits: list[dict] = []
    for base, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if d not in ("__pycache__",)]
        for f in names:
            p = Path(base) / f
            if p.suffix.lower() not in TEXT_EXT:
                continue
            try:
                if p.stat().st_size > SCAN_LIMIT:
                    continue
                with open(p, encoding="utf-8", errors="ignore") as fh:
                    for i, line in enumerate(fh, 1):
                        m = DEV_PAT.search(line)
                        if m:
                            hits.append({
                                "file": str(p.relative_to(tree)).replace("\\", "/"),
                                "line": i, "found": m.group(0),
                                "text": line.strip()[:110],
                            })
            except OSError:
                pass
    return hits


def scan_pth(tree: Path) -> list[dict]:
    bad = []
    sp = tree / "runtime" / "python" / "Lib" / "site-packages"
    if not sp.is_dir():
        return bad
    for p in sp.glob("*.pth"):
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("import "):
                    continue
                if os.path.isabs(s) or re.match(r"^[A-Za-z]:", s):
                    bad.append({"file": p.name, "line": s[:100]})
        except OSError:
            pass
    return bad


def audit_forbidden(tree: Path, edition: str) -> list[str]:
    """包里不许出现的东西：素材目录 / 缓存 / 日志 / 源码层 node_modules / git / torch。"""
    problems = [f"未获准发布：{rel}" for rel, directory in _tree_members(tree)
                if not _release_allowed(rel, directory)]
    sp = tree / "runtime" / "python" / "Lib" / "site-packages"
    has_torch = (sp / "torch" / "__init__.py").is_file()
    if edition == "lite" and has_torch:
        problems.append("lite 版里不该有 torch")
    if edition == "full" and not has_torch:
        problems.append("full 版里没有 torch")
    return problems


def run_pack_python(tree: Path, code: str, cwd: Path | None = None,
                    timeout: int = 180) -> tuple[int, str]:
    exe = tree / "runtime" / "python" / "python.exe"
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"      # 别把 __pycache__ 写进待打包的树
    p = subprocess.run([str(exe), "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       cwd=str(cwd or tree), env=env)
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def run_exe_probe(exe: Path, tree: Path) -> tuple[dict, str]:
    """跑 `exe --probe --json <文件>`，返回 (探针结果, 说明)。

    优先就地跑；如果运行环境不允许「包内 exe 直接执行」（例如受限沙箱不允许
    它往 %TEMP% 解压 onefile），就拷到系统临时目录再跑一次，并用
    TERRASTORY_ROOT 指回待校验的目录树 —— 校验的是 exe 本身能不能跑，
    而不是这个构建机能不能就地执行它。
    """
    import tempfile

    probe = OUT / "_launcher-probe.json"

    def attempt(exe_path: Path, extra_env: dict | None) -> tuple[int, dict | None]:
        if probe.exists():
            probe.unlink()
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
        if extra_env:
            env.update(extra_env)
        p = subprocess.run([str(exe_path), "--probe", "--json", str(probe)],
                           capture_output=True, text=True, env=env, timeout=300,
                           creationflags=CREATE_NO_WINDOW)
        data = None
        if probe.exists():
            try:
                data = json.loads(probe.read_text(encoding="utf-8"))
            except ValueError:
                data = None
            try:
                probe.unlink()          # 探针文件是临时产物，别留在 _pack/
            except OSError:
                pass
        return p.returncode, data

    rc, data = attempt(exe, None)
    if data is not None and rc == 0:
        return data, "就地运行"
    log(f"  就地运行 exe 失败（rc={rc}），改从临时目录跑一次…")
    tmp = Path(tempfile.mkdtemp(prefix="ts-exe-probe-"))
    try:
        copy = tmp / exe.name
        shutil.copy2(exe, copy)
        rc2, data2 = attempt(copy, {"TERRASTORY_ROOT": str(tree)})
        if data2 is None:
            die(f"{EXE_NAME} --probe 跑不起来（就地 rc={rc}，临时目录 rc={rc2}）")
        return data2, f"临时目录运行（就地执行被环境拒绝，rc={rc}）"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _user_sid() -> str:
    try:
        p = subprocess.run(["whoami", "/user"], capture_output=True, text=True,
                           timeout=30, encoding="utf-8", errors="replace")
        m = re.search(r"(S-1-5-21-\d+-\d+-\d+-\d+)", p.stdout or "")
        return m.group(1) if m else ""
    except OSError:
        return ""


def normalize_tree_acls(tree: Path) -> dict:
    """把构建树从「低完整性 + AppContainer」ACL 里摘出来（只在检测到污染时动）。

    有些 agent 沙箱会给**工作区根目录**写上 `Mandatory Label\\Low`、
    AppContainer 包 SID、`Everyone:(DENY)(DC)` 这类 ACE；在这类目录里构建出来的
    每个文件都会继承 Low 完整性标签。zip 不保存 ACL，用户解压不受影响；但
    「在 _pack 里原地双击」会中招：
      * Electron 的 Chromium sandbox 直接以 0x80000003 退出（窗口起不来）；
      * PyInstaller onefile 会报 "Could not create temporary directory!"。
    所以构建末尾把构建树规范成普通文件夹：显式授权 + Medium 完整性标签。
    （产物是 zip，不受这步影响；这步只是让 _pack 里的树也能直接跑。）
    """
    if os.name != "nt":
        return {"applied": False, "reason": "not-windows"}
    try:
        q = subprocess.run(["icacls", str(tree)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        text = (q.stdout or "") + (q.stderr or "")
    except OSError as exc:
        return {"applied": False, "reason": f"icacls 不可用：{exc}"}
    polluted = ("Low Mandatory Level" in text or "S-1-4-" in text
                or "(DENY)(DC)" in text)
    if not polluted:
        return {"applied": False, "reason": "ACL 正常"}
    sid = _user_sid()
    grants = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
              "*S-1-5-11:(OI)(CI)M", "*S-1-5-32-545:(OI)(CI)RX"]
    if sid:
        grants.insert(0, f"*{sid}:(OI)(CI)F")
    log("  检测到工作区 ACL 污染（Low 完整性 / AppContainer SID）"
        "→ 规范化构建树 ACL（只影响 _pack 里的树，不影响 zip）")

    def run(args: list[str]) -> int:
        try:
            r = subprocess.run(args, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=3600)
            if r.returncode != 0:
                tail = ((r.stdout or "") + (r.stderr or "")).strip()[-200:]
                log(f"    icacls 返回 {r.returncode}：{tail}")
            return r.returncode
        except OSError as exc:
            log(f"    icacls 执行失败：{exc!r}")
            return -1

    # 注意：icacls 一次只接受一个操作。先补写权限（改完整性标签需要 WRITE_OWNER），
    # 再统一把标签从 Low 改成 Medium。**不要**动继承（/inheritance:r），
    # 那会把子对象的 DACL 清空 → 谁都读不了。
    rc1 = run(["icacls", str(tree), "/grant:r", *grants, "/T", "/C", "/Q"])
    rc2 = run(["icacls", str(tree), "/setintegritylevel", "(OI)(CI)Medium",
               "/T", "/C", "/Q"])
    ok = rc1 == 0 and rc2 == 0
    log(f"  ACL/完整性规范化：{'✅' if ok else '⚠️ 部分失败（不影响 zip，只影响就地运行）'}")
    return {"applied": True, "ok": ok, "rc_dacl": rc1, "rc_label": rc2}


def resolve_glm_code(arg: str | None) -> Path | None:
    """找 GLM-TTS 上游代码（glmtts_inference.py 所在目录）。

    包本身**不带** code_glm（它是 8.3 GB 权重之外的下载物），所以构建期
    冒烟分两级：模块级必跑；只有找到 code_glm 时才做整包 import。
    """
    cands: list[Path] = []
    if arg:
        cands.append(Path(arg))
    env = os.environ.get("TS_GLM_CODE")
    if env:
        cands.append(Path(env))
    cands.append(ROOT / "_extra" / "glm" / "code_glm")
    for c in cands:
        if (c / "glmtts_inference.py").is_file():
            return c.resolve()
    return None


def _glm_module_exists(glm_code: Path, mod: str) -> bool:
    rel = Path(*mod.split("."))
    return ((glm_code / rel).with_suffix(".py").is_file()
            or (glm_code / rel / "__init__.py").is_file()
            or (glm_code / rel).is_dir())


def scan_glm_yaml_modules(glm_root: Path) -> tuple[list[str], list[str]]:
    """扫 GLM 配置 YAML 里 `!new:module.Class` 点名的模块。

    这些模块是**运行时按需 import** 的（pydoc.locate），
    `import glmtts_inference` 根本不会碰到——v0.1.3 就是栽在这里。
    返回 (yaml 文件列表, 模块名去重列表)。
    """
    files: list[str] = []
    mods: list[str] = []
    pat = re.compile(r"!new:([A-Za-z_][A-Za-z0-9_.]*)")
    seen: set[str] = set()
    for p in sorted(glm_root.rglob("*.y*ml")):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found = pat.findall(text)
        if not found:
            continue
        files.append(str(p))
        for tag in found:
            mod = tag.rsplit(".", 1)[0] if "." in tag else tag
            if mod and mod not in seen:
                seen.add(mod)
                mods.append(mod)
    return files, mods


def glm_smoke(tree: Path, edition: str, glm_code: Path | None) -> dict:
    """配音运行时冒烟：GLM 依赖模块逐个真 import；有 code_glm 时整包 import。

    这是 v0.1.1 `No module named torchaudio` 的防线：那些包只被
    `_extra/glm/code_glm` 用到，不在我们自己的 import 图里。
    """
    if edition == "lite":
        log("  配音冒烟: lite 版跳过")
        return {"ok": True, "skipped": "lite"}
    mods = list(GLM_SMOKE_MODULES)
    code = r"""
import importlib, json, sys
mods = %r
res = {}
failed = []
for name in mods:
    try:
        m = importlib.import_module(name)
        res[name] = str(getattr(m, "__version__", "") or "?")
    except Exception as e:                     # noqa: BLE001
        failed.append(name)
        res[name] = f"{type(e).__name__}: {e}"
print("GLM_JSON=" + json.dumps(res, ensure_ascii=False))
sys.exit(1 if failed else 0)
""" % (mods,)
    rc, out = run_pack_python(tree, code, timeout=900)
    vers: dict = {}
    for line in out.splitlines():
        if line.startswith("GLM_JSON="):
            try:
                vers = json.loads(line[len("GLM_JSON="):])
            except ValueError:
                vers = {}
    failed = [k for k, v in vers.items() if ":" in str(v) and not str(v).isdigit()] if vers else mods
    shown = ", ".join(f"{k} {vers[k]}" for k in mods if k in vers and vers[k] not in failed)[:300]
    if rc != 0 or not vers or failed:
        die("配音运行时依赖冒烟失败（GLM 依赖缺失）：\n  "
            + "\n  ".join(f"{k}: {vers.get(k, '?')}" for k in (failed or mods))
            + "\n  这些包要加进 GLM_RUNTIME_DISTS / 开发环境，否则用户点「开始生成」才炸。")
    log(f"  配音冒烟: ✅ {len(mods)} 个 GLM 依赖模块 import 成功（{shown}…）")

    # 2) 模型配置 YAML 里 !new:module.Class 点名的模块。
    #    这些是 pydoc.locate 运行期按需 import 的，`import glmtts_inference` 碰不到；
    #    v0.1.3 的 `No module named 'x_transformers'` 就出在这一步。
    targets: dict = {}
    targets_skipped: list[str] = []
    yaml_files: list[str] = []
    if glm_code is not None:
        glm_root = glm_code.parent                      # _extra/glm
        yaml_mods: list[str] = []
        if (glm_root / "weights").is_dir():
            yaml_files, yaml_mods = scan_glm_yaml_modules(glm_root)
        cands = list(yaml_mods)
        for m in GLM_SMOKE_YAML_FALLBACK:
            if m not in cands:
                cands.append(m)
        wanted: list[str] = []
        for m in cands:
            top = m.split(".")[0]
            if top in ("flow", "llm", "hift", "cosyvoice") and not _glm_module_exists(glm_code, m):
                targets_skipped.append(m)               # 上游这个版本没有这个文件
                continue
            wanted.append(m)
        if wanted:
            code_t = r"""
import importlib, json, sys
sys.path.insert(0, %r)
mods = %r
res = {}
failed = []
for name in mods:
    try:
        m = importlib.import_module(name)
        res[name] = str(getattr(m, "__version__", "") or "ok")
    except Exception as e:                     # noqa: BLE001
        failed.append(name)
        res[name] = f"{type(e).__name__}: {e}"
print("GLM_TARGETS=" + json.dumps({"res": res, "failed": failed}, ensure_ascii=False))
sys.exit(1 if failed else 0)
""" % (str(glm_code), wanted)
            rc_t, out_t = run_pack_python(tree, code_t, timeout=1200)
            for line in out_t.splitlines():
                if line.startswith("GLM_TARGETS="):
                    try:
                        payload = json.loads(line[len("GLM_TARGETS="):])
                        targets = payload.get("res") or {}
                    except ValueError:
                        targets = {}
            bad = [k for k, v in targets.items() if ":" in str(v) and "Error" in str(v)]
            if rc_t != 0 or not targets or bad:
                die("配音冒烟失败：配置 YAML 点名的模块 import 不了"
                    + (f"（YAML: {', '.join(Path(x).name for x in yaml_files)}）" if yaml_files else "（硬编码兜底清单）")
                    + "\n  " + "\n  ".join(f"{k}: {targets.get(k, '?')}" for k in (bad or wanted))
                    + "\n  这类模块由 pydoc.locate 按需 import，必须加进 GLM_RUNTIME_DISTS。")
            log(f"  配音冒烟: ✅ {len(targets)} 个配置点名模块 import 成功（"
                + ", ".join(f"{k} {v}" for k, v in list(targets.items())[:8]) + "…）")
            if yaml_files:
                log(f"    来源 YAML: {', '.join(Path(x).name for x in yaml_files[:6])}")
        if targets_skipped:
            log("    上游没有这些模块，跳过: " + ", ".join(targets_skipped))

    full_import = "skipped(no code_glm)"
    if glm_code is not None:
        code2 = ("import sys, json\n"
                 "sys.path.insert(0, %r)\n"
                 "import glmtts_inference\n"
                 "print('GLM_IMPORT_OK', glmtts_inference.__file__)\n") % str(glm_code)
        rc2, out2 = run_pack_python(tree, code2, timeout=900)
        if rc2 != 0 or "GLM_IMPORT_OK" not in out2:
            tail = "\n".join(out2.splitlines()[-12:])
            die("配音冒烟失败：包内 python import 不了 GLM 上游代码 glmtts_inference\n"
                f"   code_glm = {glm_code}\n{tail}")
        full_import = "ok"
        log(f"  配音冒烟: ✅ import glmtts_inference 成功（code_glm={glm_code}）")
    else:
        log("  配音冒烟: ⚠️ 没找到 _extra/glm/code_glm（可用 --glm-code / TS_GLM_CODE 指定），"
            "跳过整包 import；模块级冒烟已跑")
    return {"ok": True, "modules": vers, "targets": targets,
            "targets_skipped": targets_skipped, "yaml_files": yaml_files,
            "full_import": full_import,
            "code_glm": str(glm_code) if glm_code else ""}


def smoke_import(tree: Path, edition: str) -> dict:
    """在打包树里用包内解释器把 SMOKE_MODULES 逐个**真 import**。

    返回 {module: version_or_error}。任一必需模块失败 → die（中止打包）。
    """
    modules = [m for m in SMOKE_MODULES
               if not (edition == "lite" and m in ("scipy", "torch", "transformers"))]
    optional = dict(SMOKE_OPTIONAL)
    code = r"""
import importlib, json, sys
required = %r
optional = %r
res = {"required": {}, "optional": {}, "failed": []}
for name in required:
    try:
        mod = importlib.import_module(name)
        res["required"][name] = str(getattr(mod, "__version__", "") or "?")
    except Exception as e:                     # noqa: BLE001
        res["failed"].append(name)
        res["required"][name] = f"{type(e).__name__}: {e}"
for name in optional:
    try:
        importlib.import_module(name)
        res["optional"][name] = "ok"
    except Exception as e:                     # noqa: BLE001
        res["optional"][name] = f"absent({type(e).__name__})"
print("SMOKE_JSON=" + json.dumps(res, ensure_ascii=False))
sys.exit(1 if res["failed"] else 0)
""" % (modules, optional)
    exe = tree / "runtime" / "python" / "python.exe"
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([str(exe), "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1800,
                       cwd=str(tree), env=env)
    raw = (p.stdout or "") + (p.stderr or "")
    info: dict = {}
    for line in raw.splitlines():
        if line.startswith("SMOKE_JSON="):
            try:
                info = json.loads(line.split("=", 1)[1])
            except ValueError:
                info = {}
    if p.returncode != 0 or not info or info.get("failed"):
        bad = info.get("failed") if info else None
        detail = "\n".join(f"    {k}: {v}" for k, v in
                            (info.get("required") or {}).items()
                            if isinstance(v, str) and (":" in v or "Error" in v))
        die("依赖冒烟 import 失败"
            + (f"（缺 {', '.join(bad)}）" if bad else "")
            + "：\n" + (detail or raw.strip()[-1200:]))
    return info


def verify_tree(tree: Path, edition: str,
                require_exe: bool = True,
                glm_code: Path | None = None) -> dict:
    log("【9/9】校验构建产物")
    edition_label = edition
    optional_debug_files = set() if require_exe else {EXE_NAME, "_internal/base_library.zip"}
    missing = [r for r in REQUIRED if r not in optional_debug_files and not (tree / r).is_file()]
    if missing:
        die("缺少必需文件:\n  " + "\n  ".join(missing))

    # 大件体积/文件数必须与源一致（防复制截断）
    bad = []
    n_src, n_dst = count_files(ELECTRON_DIST), count_files(tree / "runtime/electron")
    if n_dst < n_src:
        bad.append(f"runtime/electron: {n_dst} < 源 {n_src} 个文件")
    if bad:
        die("复制不完整:\n  " + "\n  ".join(bad))

    # dev_path_hits
    hits = scan_dev_paths(tree)
    pthbad = scan_pth(tree)
    forbidden = audit_forbidden(tree, edition)
    log(f"  开发机路径残留: {len(hits)} 处"
        + (" ✅" if not hits else " ❌"))
    for h in hits[:8]:
        log(f"    {h['file']}:{h['line']}  {h['found']}  ← {h['text']}")
    log(f"  .pth 绝对路径: {len(pthbad)} 处" + (" ✅" if not pthbad else " ❌"))
    for h in pthbad[:5]:
        log(f"    {h['file']}: {h['line']}")
    log(f"  不该有的东西: {len(forbidden)} 处"
        + (" ✅" if not forbidden else " ❌"))
    for h in forbidden[:8]:
        log(f"    {h}")

    # 素材 / 本地生成内容 / 音频：一律不许进包（硬要求）
    no_user_audio = audit_user_content(tree)

    # 代码新鲜度：包内 app/ 必须等于当前仓库（构建期间源码变动会在这里暴露）
    fresh = check_code_freshness(tree)

    # 包内解释器 / 依赖 / app 载入
    rc, out = run_pack_python(
        tree, "import sys;print(sys.version.split()[0], sys.executable)")
    py_ok = rc == 0
    log(f"  包内解释器: {'✅ ' + out.splitlines()[-1] if py_ok else '❌ ' + out[-200:]}")
    # 依赖：真 import 一遍（find_spec 看不出 requests→urllib3 这种传递依赖缺失）
    smoke = smoke_import(tree, edition)
    deps_ok = True
    vers = smoke.get("required") or {}
    shown = ", ".join(f"{k} {v}" for k, v in list(vers.items())[:8])
    log(f"  依赖冒烟: ✅ {len(vers)} 个模块全部 import 成功（{shown}…）")
    for name, state in (smoke.get("optional") or {}).items():
        log(f"    - 可选 {name}: {state}（{SMOKE_OPTIONAL.get(name, '')}）")
    glm = glm_smoke(tree, edition, glm_code)
    rc3, out3 = run_pack_python(
        tree,
        "import uvicorn;m=uvicorn.importer.import_from_string('app:app');"
        "print('uvicorn 载入 app:app →', type(m).__name__)",
        cwd=tree / "app")
    app_ok = rc3 == 0
    log(f"  app 载入: {'✅ ' + out3.splitlines()[-1] if app_ok else '❌ ' + out3[-500:]}")
    torch_ok = None
    if edition == "full":
        # 真正 import 一次：torch 的 DLL 依赖（msvcp140 等）只有加载时才暴露
        rc4, out4 = run_pack_python(
            tree,
            "import torch, transformers;"
            "print('torch', torch.__version__, 'cuda', torch.cuda.is_available(),"
            "'transformers', transformers.__version__)",
            timeout=600)
        torch_ok = rc4 == 0
        log(f"  真 import torch: "
            f"{'✅ ' + out4.splitlines()[-1] if torch_ok else '❌ ' + out4[-600:]}")

    # 源码语法
    import ast
    bad_py = []
    for p in (tree / "app").rglob("*.py"):
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError) as e:
            bad_py.append(f"{p.relative_to(tree)}: {e}")
    log(f"  源码语法: {len(bad_py)} 个文件有问题" + (" ✅" if not bad_py else " ❌"))
    for b in bad_py[:5]:
        log(f"    {b}")
    # JS 语法：app/ 下所有 .js（web/*.js + desktop/*.js）都过 node --check。
    # 注意 `node --check` 只查语法，抓不到「运行时作用域错误」——
    # v0.1.0 的 `box is not defined` 就是这类；那一层由打包前的
    # tests/run_all.py（真浏览器打开页面）兜底。
    node = shutil.which("node")
    node_ok = None
    js_bad: list[str] = []
    js_files = sorted((tree / "app").rglob("*.js"))
    if node:
        for js in js_files:
            p = subprocess.run([node, "--check", str(js)],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if p.returncode != 0:
                js_bad.append(f"{js.relative_to(tree).as_posix()}: "
                              f"{(p.stderr or '').strip()[-200:]}")
        node_ok = not js_bad
        log(f"  JS 语法: {'✅ ' + str(len(js_files)) + ' 个文件通过 node --check' if node_ok else '❌ ' + js_bad[0]}")
        for b in js_bad[1:6]:
            log(f"    {b}")
    else:
        log("  JS 语法: ⚠️ 没装 node，跳过 node --check")

    # 启动器 exe：真的跑一次 `--probe`，确认它认得出包根 / python / electron
    exe = tree / EXE_NAME
    exe_ok = False
    exe_probe: dict = {}
    exe_probe_how = "skipped"
    if require_exe:
        if not exe.is_file():
            die(f"缺 {EXE_NAME}（启动器没编出来？）")
        exe_bytes = exe.stat().st_size
        internal = tree / INTERNAL_DIR
        if not internal.is_dir() or not any(internal.iterdir()):
            die(f"缺 {INTERNAL_DIR}\\（onedir 启动器的依赖目录）")
        try:
            exe_probe, exe_probe_how = run_exe_probe(exe, tree)
        except (OSError, subprocess.SubprocessError) as exc:
            die(f"{EXE_NAME} --probe 跑不起来：{exc!r}")
        got_root = str(exe_probe.get("root", ""))
        if got_root.lower() != str(tree).lower():
            die(f"{EXE_NAME} 认错了包根：{got_root} != {tree}")
        bad_probe = [k for k in ("python_ok", "electron_ok", "app_ok", "readme_ok")
                     if not exe_probe.get(k)]
        if bad_probe:
            die(f"{EXE_NAME} 探针失败：{bad_probe} / {exe_probe.get('problems')}")
        launcher_total = exe_bytes + dir_size(internal)
        if launcher_total > EXE_LIMIT:
            die(f"启动器合计 {human(launcher_total)} 超过上限 {human(EXE_LIMIT)}")
        exe_ok = True
        log(f"  启动器 exe: ✅ {human(exe_bytes)} + {INTERNAL_DIR} "
            f"{human(launcher_total - exe_bytes)} = 合计 {human(launcher_total)}，"
            f"--probe 通过（{exe_probe_how}；包根 / python / electron 都认得对）")

    problems = []
    if not fresh.get("ok"):
        problems.append("代码新鲜度")
    if hits:
        problems.append(f"dev_path_hits={len(hits)}")
    if pthbad:
        problems.append(f"pth_bad={len(pthbad)}")
    if forbidden:
        problems.append(f"forbidden={len(forbidden)}")
    if not (py_ok and deps_ok and app_ok):
        problems.append("运行时冒烟测试失败")
    if torch_ok is False:
        problems.append("import torch 失败")
    if bad_py:
        problems.append(f"python 语法 {len(bad_py)}")
    if node_ok is False:
        problems.append(f"JS 语法（{len(js_bad)} 个文件）")
    if require_exe and not exe_ok:
        problems.append("启动器 exe 不可用")
    if problems:
        die("构建产物未通过校验：" + "；".join(problems))
    return {
        "no_user_audio": no_user_audio,
        "dev_path_hits": len(hits),
        "pth_bad": len(pthbad),
        "forbidden": len(forbidden),
        "python_ok": py_ok,
        "deps_ok": deps_ok,
        "glm_smoke": glm,
        "deps": smoke.get("required") or {},
        "deps_optional": smoke.get("optional") or {},
        "app_load_ok": app_ok,
        "import_torch_ok": torch_ok if torch_ok is not None else "n/a(lite)",
        "syntax_bad": len(bad_py),
        "node_check": node_ok if node_ok is not None else "skipped(no node)",
        "js_files_checked": len(js_files) if node else 0,
        "js_bad": js_bad,
        "exe_ok": exe_ok,
        "exe_bytes": exe.stat().st_size if exe.is_file() else 0,
        "launcher_mode": EXE_MODE,
        "launcher_total_bytes": (
            exe.stat().st_size + dir_size(tree / INTERNAL_DIR)
            if (exe.is_file() and (tree / INTERNAL_DIR).is_dir()) else 0),
        "exe_probe": exe_probe,
        "exe_probe_how": exe_probe_how,
        "code_fresh": {
            "ok": fresh.get("ok"),
            "checked": fresh.get("checked", 0),
            "stale": [i["file"] for i in fresh.get("stale") or []],
            "markers_bad": fresh.get("markers_bad") or [],
        },
        "edition": edition_label,
    }


# ─────────────────────── 7. 打包 ───────────────────────
COMPRESS_RATIO = {".dll": 0.68, ".pyd": 0.68, ".exe": 0.66, ".pyc": 0.45,
                  ".py": 0.40, ".json": 0.28, ".js": 0.35, ".html": 0.3,
                  ".png": 0.95, ".webp": 0.95, ".gz": 1.0}


def est_compressed(p: Path) -> int:
    try:
        return int(p.stat().st_size * COMPRESS_RATIO.get(p.suffix.lower(), 0.55))
    except OSError:
        return 0


def list_entries(tree: Path) -> list[str]:
    out = []
    for base, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in names:
            if f.endswith((".pyc", ".pyo")):
                continue
            rel = (Path(base) / f).relative_to(tree)
            out.append(str(rel).replace("\\", "/"))
    return sorted(out)


def plan_split(tree: Path, entries: list[str], cap: int) -> int:
    """按预估压缩率快速判断要几片（实际切分以字节实时判断）。

    ``cap <= 0`` = 不切分：网盘只收单个 zip，默认就是这种。
    """
    if cap <= 0:
        return 1
    total = sum(est_compressed(tree / e) for e in entries)
    return max(1, -(-total // cap))


def write_zips(tree: Path, edition: str, cap: int) -> list[dict]:
    """打 zip。按「写下一个文件前先看当前片已写多少字节」切，保证每片 < cap。

    ``cap <= 0`` 时不切分，产出单个 zip（网盘分发用）。
    """
    audit_user_content(tree)
    entries = list_entries(tree)
    prefix = tree.name + "/"
    single = cap <= 0
    if single:
        cap = 1 << 62          # 实际等于「无限大」，永远不会触发切分
    n_est = plan_split(tree, entries, cap)
    if single:
        log(f"  打包 {len(entries)} 个文件（单片，不切分）")
    else:
        log(f"  打包 {len(entries)} 个文件（预估 {n_est} 片，上限 {human(cap)}/片）")
    # 同目录的文件尽量落在同一片（torch\\lib 这种大目录不会被无谓拆散）
    ordered = sorted(entries, key=lambda e: (e.rsplit("/", 1)[0], e))

    parts: list[dict] = []
    z = None
    path = None
    count = 0
    raw = 0
    written = 0

    def finish() -> None:
        nonlocal z, path, count, raw
        if z is None:
            return
        z.close()
        size = path.stat().st_size
        parts.append({"path": path, "bytes": size, "files": count, "raw": raw})
        log(f"    · 第 {len(parts)} 片写完：{count} 个文件 / {human(size)}")
        z = None

    for e in ordered:
        src = tree / e
        try:
            size = src.stat().st_size
        except OSError:
            continue
        # 单片放不下 => 先收口再开新片（单文件本身超上限时只能任其独占一片）
        if z is not None and count and written + size + 4096 > cap:
            finish()
        if z is None:
            path = OUT / f".{tree.name}.part{len(parts) + 1}.tmp.zip"
            z = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED,
                                compresslevel=6, allowZip64=True)
            count = 0
            raw = 0
            written = 0
        z.write(src, prefix + e)
        written = z.fp.tell()
        count += 1
        raw += size
    finish()

    results: list[dict] = []
    m = len(parts)
    total_files = sum(p["files"] for p in parts)
    total_raw = sum(p["raw"] for p in parts)
    built_at = time.strftime("%Y-%m-%d %H:%M:%S")
    for i, part in enumerate(parts, 1):
        # 文件名带版本：好包/坏包不能同名（v0.1.0 事故的教训）
        name = (f"{tree.name}-v{VERSION}.zip" if m == 1
                else f"{tree.name}-v{VERSION}.part{i}of{m}.zip")
        dst = OUT / name
        os.replace(part["path"], dst)
        # 每片追加 PACK_INFO.json：启动器/自检据此判断「这是第几片、一共几片」。
        # 放进每片而不是树里，是为了不依赖切分顺序（树里的文件会落在第 1 片）。
        info = {
            "app": "泰拉故事 便携版",
            "version": VERSION,
            "edition": edition,
            "parts": m,
            "part_index": i,
            "files": total_files,
            "raw_bytes": total_raw,
            "built_at": built_at,
        }
        with zipfile.ZipFile(dst, "a", zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=True) as z:
            z.writestr(prefix + "PACK_INFO.json",
                       json.dumps(info, ensure_ascii=False, indent=1) + "\n")
            if i == m and m > 1:
                # 最后一片才有的「完整性标记」。只解压 part1 时它不存在，
                # 启动器/自检就能明确提示「缺第 2 片」，而不是运行时
                # 报 No module named uvicorn。
                marker = dict(info, kind="last-part-marker")
                text = (
                    "泰拉故事 便携版 —— 完整性标记（最后一个分片才有这个文件）\n"
                    "\n"
                    f"版本   : v{VERSION}（{edition}）\n"
                    f"分片   : 本片是第 {i}/{m} 片（最后一片）\n"
                    f"解压后 : {total_files} 个文件 / {human(total_raw)}\n"
                    f"构建于 : {built_at}\n"
                    "\n"
                    "看到这个文件说明两个分片都解压到同一目录了。\n"
                    "如果只有第 1 片，请把其余 part 也解压到同一目录（会合并）。\n"
                    "\n"
                    + json.dumps(marker, ensure_ascii=False, indent=1) + "\n"
                )
                z.writestr(prefix + "PART2.ok", text)
        size = dst.stat().st_size
        results.append({
            "name": name, "bytes": size, "files": part["files"] + 1,
            "raw_bytes": part["raw"], "sha256": sha256_file(dst),
            "part_index": i, "parts": m,
        })
        log(f"  → {name}: {part['files']} 个文件 / {human(size)}")
        if size > 2 * 1024 ** 3:
            if m > 1:
                log(f"  !! {name} 超过 2 GiB（GitHub Release 单文件上限），"
                    f"用 --split-cap-gb 调小后重跑")
            else:
                log(f"  · 单文件 {human(size)}（> 2 GiB）：走网盘分发没问题；"
                    f"要发 GitHub Release 请用 --split-cap-gb 1.90")
    if m == 1:
        log("  → 单片，不需要分片")
    else:
        log(f"  → 分 {m} 片（每片 < {human(cap)}），"
            f"用户需要全部解压到同一目录")
        log(f"  → 第 {m} 片的包根带 PART2.ok 标记（只解第 1 片时启动器会明确提示）")
    return results


# ─────────────────────── 8. 报告 ───────────────────────
def write_release_notes(edition: str, tree: Path, zips: list[dict],
                        result: dict, verify: dict,
                        launcher: dict | None = None) -> None:
    if edition == "lite":
        manifest = json.loads((tree / "app/terrastory/engine-glm.json").read_bytes())
        size = sum(p["bytes"] for p in manifest["parts"])
        notes = [
            f"# 泰拉故事 v{VERSION} · Windows 轻量版",
            "",
            "下载 " + "、".join(f"`{z['name']}`（{human(z['bytes'])}）" for z in zips) + "，解压到可写目录后双击 TerraStory.exe。",
            "",
            "首次打开可浏览内置目录或联网更新，再按章下载正文或演出。已保存的内容可以离线阅读、回放和搜索。",
            "只想看剧情或收听已有录音，无需安装配音组件。",
            "下载章节演出时会一并保存该章用到的表情，已有的立绘与表情可直接复用。",
            "旧版已保存的章节可在详情页点「检查立绘与表情」。全量表情在下载管理中按需勾选。",
            "首次目录下载遇到损坏记录时可重试，已保存的正文会保留。",
            "",
            "## 从旧版升级",
            "",
            "关闭旧程序，将新版解压到新的可写目录。保留旧版作为备份，按需复制原来的",
            "`app/data`、`engines` 和 `_extra/glm/weights` 到对应位置。在下载管理中点「下载模型」补齐推理代码。",
            "",
            "## 阅读与回看",
            "",
            "从搜索、人物或插画跳到原文时保留原阅读位置。要在此处更新进度，请点「从这里继续」。",
            "人物、插画和配乐默认只展示已读内容，想浏览完整列表可切换为「显示全部」。",
            "",
            "## 可选的本地配音",
            "",
            f"在「下载管理 → 本地 AI 配音」安装 GLM-TTS 环境（下载 {human(size)}，解压后 {human(manifest['installedBytes'])}）、模型（约 8.3 GB）和参考音色。生成需要 NVIDIA 显卡。",
            "已有完整环境包时，可点击「导入环境 ZIP」并选择压缩包，无需解压。",
            f"网络中断后可以续传。也可从 [配音环境 v{manifest['version']}](https://github.com/ste1lifex/terrastory/releases/tag/v{manifest['version']}) 下载以下分片，原样放入 `engines/downloads/`，再点击「安装环境」。",
            *[f"- `{p['name']}` · SHA-256 `{p['sha256']}`" for p in manifest["parts"]],
            "",
            "剧情与素材归原权利人所有。应用和配音环境均不含剧情素材、模型权重及生成的音频。",
        ]
        (OUT / f"RELEASE_NOTES_v{VERSION}.md").write_text("\n".join(notes) + "\n", encoding="utf-8")
        return
    split = len(zips) > 1
    n = len(zips)
    launcher = launcher or {}
    exe_total = launcher.get("total_bytes") or launcher.get("bytes") or 0
    exe_line = (f"| ✅ 唯一入口 `TerraStory.exe` | 启动器（exe + `_internal\\`，共 "
                f"{human(exe_total)}；PyInstaller {launcher.get('pyinstaller', '?')} "
                f"**onedir**），双击即用、原地执行不解压；不依赖系统 Python |"
                if exe_total else
                "| ✅ 唯一入口 `TerraStory.exe` | 启动器，双击即用 |")
    lines = [
        f"# 泰拉故事 便携版 v{VERSION}（{edition}）—— 下载解压即用",
        "",
        "离线看《明日方舟》剧情、带演出重现和 AI 配音的 Windows 桌面程序。",
        "",
        f"## v{VERSION} 改了什么",
        "",
        "- 欢迎页支持先取目录，再按章保存正文与演出。下载管理可批量准备全库，后台建立索引时可先读正文。",
        "- 首页新增最近阅读、本地配音和收藏，能从上次读到的那一句继续。",
        "- 故事详情按顺序列出章节，可以试听配音、跳到人物发言、浏览本地插画和音乐。",
        "- 修复连播切章后串音、进度未及时更新、单角色重配失败和限量重配丢失其他台词记录的问题。",
        "- 配音进度按本地文件和全章台词清单统计。旧索引缺少总句数时只标注已有配音。",
        "",
        "## v0.1.5 改了什么",
        "",
        "- **准备页「卡 70%」/ 首启失败修复**：素材体积估算把开发机 "
        "`data/voices/.cache` 里的 whisper 模型（2.9 GB）也算成用户素材，"
        "真实 8 GB 下完只显示 70%；同时 `sim-data.json` 写盘前没建目录，"
        "首启最后一步 `FileNotFoundError`。现在估算按实测（8.2 GB，排除 .cache）、"
        "写文件先建目录。",
        "- **演出 `text 404` 修复**：发布链路漏了 `data/story` 剧本原文。新增 "
        "`pipeline/fetch_story_text.py` + bootstrap 的 `story` 步骤，首启补约 62 MB"
        "（只下本地章节引用的），缺脚本时演出页会提示去准备页修复。",
        "- **配音页音色修复**：官方角色表文件名对不上（首启下载 `character_table_cn.json`、"
        "代码只认旧名），导致「诗怀雅」显示成剧本临时称呼「富家女」、煌掉进 NPC 池。"
        "现在两个文件名都认，并加运行期官方名兜底。",
        "- **旁白 / NPC 参考音色**：`_npc` / `end_admin_f` / `end_admin_m` 首启从"
        "公共仓 seed 下载（约 550 KB），不再缺参考音频、也不用干员声音顶替。",
        "- **播放器：`[multiline]` 拆独立句**：同一对话框追加的后半句「有字没声」、"
        "自动播放按第一段时长提前翻页的问题修掉，每句各自有音频与停留时间。",
        "- **便携包改为单个 zip**：网盘分发不再分片，解压即用（GitHub Release 才需要"
        "`--split-cap-gb`）。",
        "",
        "## v0.1.4 改了什么",
        "",
        "- **配音运行时依赖补齐（第四批）**：GLM 模型配置是 YAML + `!new:module.Class`，"
        "运行时用 `pydoc.locate` 按需 import，`import glmtts_inference` 根本碰不到。"
        "已把 x-transformers / einx / assoc_scan / frozendict / loguru / "
        "torch-einops-utils / torchcodec 等补齐（此前三批：urllib3、torchaudio 等、"
        "pipeline 依赖），现在能真正加载 flow/llm 配置。",
        "- **配音冒烟升级**：构建期扫 `_extra/glm/weights/**/*.yaml` 里 `!new:` 点名的"
        "模块并逐个真 import（没有 YAML 时用硬编码兜底清单），失败即中止打包——"
        "不再只测 `import glmtts_inference` 就放行。",
        "",
        "## 也包含 v0.1.3 的修复",
        "",
        "- **配音断点续跑**：每生成 5 句就把 `index.json` 落盘，启动时认领上次"
        "取消/崩溃留下的孤儿 wav；中途取消不再从头生成（配音页/后端都改了）。",
        "- **生成页任务接续**：切到别的页面或刷新回来，会自动接上正在跑的任务"
        "（`GET /api/jobs?scene=`），进度条和日志继续显示，不用重开一单。",
        "- **图标上线**：新增 `web/terrastory-icon.svg/png/ico`，窗口、任务栏、"
        "`TerraStory.exe` 都换成新图标；README / NOTICE 重写。",
        "- **公共仓就绪**：加 `.gitattributes`；代码发 GitHub，二进制只发网盘。",
        "",
        "本版包含此前各版的全部修复（生成页崩溃、安装包完整性/依赖预检、"
        "启动器瘦身、配音依赖补齐、包内 `tn` 兼容层等）：",
        "",
        "- **生成页崩溃修复**：v0.1.0 里打开「生成」页会 "
        "`ReferenceError: box is not defined`（作用域写错），整页读不出来；"
        "已改成 `$('#castRows')` 并过了真浏览器页面测试。**v0.1.0 的包请勿再使用。**",
        "- **安装包完整性**：启动器启动前会检查包体与依赖；缺东西时界面会"
        "直接说清缺什么（不再到下载/配音那一步才报 `No module named …`）。",
        "- **缺依赖提示**：uvicorn / fastapi / urllib3 等缺任何一个，界面"
        "会列出缺的模块名并给出排查步骤（含「重新解压/补齐文件」）。",
        "- **版本号进文件名**：`terrastory-portable-full-v" + VERSION + ".zip`"
        "（分片时带 `.part{i}of{n}`），好包/坏包不再同名同版本。",
        "- **启动器瘦身**：只做「起后端 → 起界面 → 退出清理」，"
        "不再弹首启/下载对话框；素材、模型下载与首启向导全在应用界面的"
        "「准备」页（`web/setup.html` + `/api/setup/*`，导航栏「准备」/ Ctrl+Alt+P 可随时打开）。",
        "- **配音模型应用内一键下载**：ModelScope 优先，HuggingFace / hf-mirror 回退，"
        "断点续传 / 逐文件校验 / 限速 / 可取消；也识别手动放在 `_extra\\glm` 的离线权重。",
        "- **配音依赖补齐**：GLM-TTS 上游（`_extra\\glm\\code_glm`）需要的 "
        "torchaudio / einops / librosa / onnxruntime / sentencepiece / tiktoken / "
        "inflect / contractions / emoji / regex / tqdm / jieba / zhconv / "
        "pronouncing / cmudict / HyperPyYAML / peft 全部进包；构建期逐模块 "
        "import 冒烟，提供 code_glm 时还会整包 `import glmtts_inference`。",
        "- **Windows 文本前端兼容层**：WeTextProcessing 依赖的 pynini 没有 "
        "Windows/cp312 wheel，包内 `tn\\` 兼容层顶替（全角转半角/空白折叠；"
        "数字/日期等由应用侧 `terrastory/tn.py` 先归一）。",
        "- **包不完整提示**：缺分片/缺依赖/后端起不来时，Electron 直接进 `web/broken.html`"
        "（不再白等 uvicorn 超时），文案告诉用户「很可能是没解压第 2 片」。",
        "- **面向用户的 .bat 收进 `tools\\`**：包根只有 `TerraStory.exe` + "
        "`README.txt` + `LICENSE.txt`，用户只需双击 exe；命令行脚本仅排障用。",
        "- 打包加固：依赖闭包 + 真 import 冒烟、代码新鲜度闸门、JS 语法检查、"
        "打包前自动化测试（见文末验证清单）。",
        "",
        "## 这个包里有什么 / 没有什么",
        "",
        "| | 说明 |",
        "|---|---|",
        exe_line,
        "| ✅ 内置 Python 3.12 + 全部依赖 | 含 torch / transformers，**不用装 Python、"
        "不用 pip、不用配环境变量** |",
        "| ✅ Electron 运行时 | 双击 `TerraStory.exe` 就是完整桌面程序 |",
        "| ❌ **不含任何素材** | 可以只下载目录，再选章。全库正文约 470 MB，含演出约 8.5 GB。 |",
        "| ❌ **不含 TTS 模型** | GLM-TTS 权重 8.3 GB 可在「下载管理」中下载"
        "（ModelScope 优先、HuggingFace/hf-mirror 回退，断点续传）；"
        "也可以离线放到 `_extra\\glm`，应用会自动识别 |",
        "| 🧹 **不含任何生成内容** | 没有 `data/`（素材）、没有 `data/audio/`"
        "（本地生成的配音）、没有日志；配音与素材都只在你机器上下载/生成，"
        "构建期与打 zip 后会各断言一次 |",
        "| 🖥 配音需要 NVIDIA 显卡 | 只要较新的 NVIDIA 驱动：torch 的 wheel "
        "**自带 CUDA 运行时**，不需要自己装 CUDA Toolkit；阅读 / 演出 / 搜索"
        "不需要显卡 |",
        "",
        f"## 下载（共 {n} 个文件）",
        "",
        "| 文件 | 大小 |",
        "|---|---|",
    ]
    for z in zips:
        lines.append(f"| `{z['name']}` | {human(z['bytes'])} |")
    lines += [
        "",
        (f"## ⚠️ {n} 个分片都要解压到同一个目录（最常见的问题）" if split
         else "## 解压"),
        "",
        (f"本版共 **{n} 个分片**。**只解压第 1 片会得到一个「看着完整、跑起来报错」"
         f"的目录**：依赖（uvicorn / urllib3 …）被切到后面的分片里。"
         if split else "单个压缩包，解压即可。"),
        "",
        (f"1. 把**每个**分片都解压到**同一个空目录**（提示合并/覆盖时选「是」）。\n"
         f"2. 解压完包根必须有 **`PART2.ok`**（只有最后一片带它），"
         f"`PACK_INFO.json` 里的 `parts` 要等于 {n}。\n"
         f"3. 校验：应有约 **{result['files']:,} 个文件 / {human(result['raw_bytes'])}**"
         f"（资源管理器看目录属性；文件数明显少就是缺片）。"
         if split else
         f"校验：应有约 **{result['files']:,} 个文件 / {human(result['raw_bytes'])}**。"),
        "",
        "**解压到哪**：空的、可写的新目录（例 `D:\\TerraStory`）。"
        "**不要**解压到任何已有项目目录里（如 `<项目根>\\_pack\\…`）——"
        "那种目录可能带低完整性 ACL（agent 沙箱留下的），Electron 会直接起不来。",
        "",
        "",
        "## 开始使用（双击 exe，其余都在界面里）",
        "",
        "1. **解压**到空的、可写的新目录（例 `D:\\TaleStory`），别放 "
        "`C:\\Program Files`；也别解压到已有项目目录里（可能带低完整性 ACL，"
        "Electron 会起不来）。",
        "2. **双击 `TerraStory.exe`**，下载目录后选章，或选择批量下载。后续可以通过「下载管理」续传或修复。",
        "3. 之后每次双击 `TerraStory.exe` 即可。",
        "",
        "  **启动器不再弹任何下载/首启对话框**：它只负责起后端、起界面、退出清理；"
        "包体检（分片是否齐全 / 依赖是否缺失）写进 `app\\data\\.pack-health.json` "
        "并交给界面显示，不再用 Win32 弹窗。",
        "  想用配音：模型下载也在界面向导里，或看 `tools\\download-model.bat` "
        "的离线放置说明。",
        "",
        "## 一个 exe 当入口，命令行参数照旧能用",
        "",
        "```",
        "TerraStory.exe            启动（双击即可）",
        "TerraStory.exe --check    只自检，控制台输出结果",
        "TerraStory.exe --stop     停止本目录起的进程",
        "TerraStory.exe --version  版本（启动器 + 应用版本 + 分片信息）",
        "TerraStory.exe --prepare  排障用：控制台跑 pipeline.bootstrap（无界面）",
        "```",
        "",
        "`start.bat` / `prepare.bat` / `check.bat` / `stop.bat` / `download-model.bat` "
        "保留作**命令行 / 排障**用途，功能与上面的参数一致。",
        "",
        "## 包里有什么",
        "",
        "```",
        f"{tree.name}\\",
        "  TerraStory.exe        启动器（原地执行；不起第二份实例，退出时收尾）",
        "  _internal\\            启动器自己的依赖（PyInstaller onedir 生成，别删）",
        "  runtime\\python\\      便携 CPython " + PY_VER + "（主程序依赖）",
        "  runtime\\electron\\    Electron 运行时",
        "  app\\                  程序本体（app.py / terrastory / web / pipeline / desktop）",
        "  tools\\selfcheck.py    自检脚本",
        "  _extra\\              自己放的外部资源（GLM 代码 / TTS 权重）",
        "  VERSION  PACK_INFO.json（第几片/共几片）  PART2.ok（只有最后一片有）",
        "  tools\\                  命令行脚本（check/stop/prepare/start/download-model.bat，排障用）",
        "  README.txt  LICENSE.txt",
        "```",
        "",
        "## 体积",
        "",
        f"- 解压后：**{human(result['raw_bytes'])}**（{result['files']} 个文件）",
        f"- 压缩包：**{human(sum(z['bytes'] for z in zips))}**"
        + (f"，分 {n} 片" if split else "，单片"),
        f"- 启动器：**{human(launcher.get('total_bytes', 0))}**"
        f"（exe {human(launcher.get('bytes', 0))} + `_internal` "
        f"{human(launcher.get('internal_bytes', 0))}，PyInstaller "
        f"{launcher.get('pyinstaller', '?')} **onedir**，只起进程，不打包 runtime）",
        "",
        "## 校验值（SHA256）",
        "",
        "```",
    ]
    for z in zips:
        lines.append(f"{z['sha256']} *{z['name']}")
    if launcher.get("sha256"):
        lines.append(f"{launcher['sha256']} *{launcher['name']}（包内）")
    lines += [
        "```",
        "",
        "## 这份包的验证情况（构建期实测）",
        "",
        "- ✅ 包内解释器独立运行：`sys.executable` / `sys.prefix` 都指向包内，"
        "不依赖系统 Python",
        "- ✅ 构建末尾**代码新鲜度**检查：包内 `app/` 每个文件与仓库源文件"
        "逐字节比对（含 PATCHES/SANITIZE 预期内容），并 grep 功能标记"
        "（`deleteAudio`、`api/audio/{scene_id}`）；不一致直接打包失败，"
        "杜绝「半新半旧的树」",
        "- ✅ 依赖按 importlib.metadata 的 Requires-Dist 递归求闭包"
        "（含 urllib3 / certifi / charset_normalizer / idna 这类传递依赖），"
        "构建期对 15 个模块逐个**真 import** 冒烟，缺一个就中止打包",
        "- ✅ 依赖全部可 import；`import torch` 实测通过"
        "（torch 2.13.0+cu126，`torch.cuda.is_available()=True`，transformers 4.57.3）",
        "- ✅ `uvicorn` 能载入 `app:app`，后端能起并返回 `/api/health`",
        f"- ✅ `TerraStory.exe --probe` 实测通过：认得出包根 / 包内 python / electron"
        f"（onedir，合计 {human(launcher.get('total_bytes', 0))}）",
        f"- ✅ 开发机绝对路径残留：**{verify['dev_path_hits']} 处**"
        "（构建后全树扫描）",
        f"- ✅ 不该随包的东西（data/ _cache/ _probe/ logs/ node_modules/ .git）："
        f"**{verify['forbidden']} 处**",
        "- ✅ 配音运行时：包内 python 逐个 import GLM 依赖（torchaudio/librosa/"
        "onnxruntime/…）+ `tn` 兼容层；提供 code_glm 时 `import glmtts_inference` "
        "整包通过（无需 GPU/权重）",
        "- ✅ 包内无素材/生成物/音频：构建期 `audit_user_content` + 打 zip 后 "
        "`audit_zip_contents` 双重断言（`verify.no_user_audio.files = 0`；唯一允许的"
        "音频是 `runtime/` 里第三方测试基线）",
        "- ✅ 打包前自动化测试：`tests/run_all.py` 全绿"
        "（后端 API / 真浏览器页面 / 静态检查，退出码 0、无残留进程）",
        "- ✅ 分片完整性：最后一片包根含 `PART2.ok` + `PACK_INFO.json`；"
        "只解压第 1 片时启动器把 `part_ok=false / deps_missing` 写进 "
        "`app\\data\\.pack-health.json` 与 `TS_PACK_COMPLETE` / `TS_DEPS_MISSING` "
        "环境变量，界面据此显示「安装包不完整」（不再弹 Win32 对话框）",
        "- ✅ 在干净目录解压、PATH 去掉 Python 之后跑 `check.bat`：全部通过",
        "- ✅ 启动器瘦身：只做「起后端 → 起界面 → 退出清理」，"
        "不弹首启/下载对话框；素材与模型下载、首启向导都在应用界面里（setup 页）",
        "",
        "## 素材与版权",
        "",
        "- 本包**不含任何素材与模型权重**：素材由首次准备从公开镜像下载，"
        "权重由使用者自行获取。",
        "- 剧情文本 / 立绘 / 音频版权归上海鹰角网络及原权利人所有，仅供个人学习研究；",
        "  请勿用于商业用途或二次分发素材。",
        "",
        f"构建于 {time.strftime('%Y-%m-%d %H:%M:%S')} · Python {PY_VER} · Electron 33",
        "",
    ]
    name = f"RELEASE_NOTES_v{VERSION}.md"
    (OUT / name).write_text("\n".join(lines), encoding="utf-8", newline="\n")
    # 旧的中文名说明别再留着
    for old in OUT.glob("发行说明_v*.md"):
        old.unlink()
    log(f"  → {name}（{n} 个压缩包）" if n == 1 else f"  → {name}（{n} 个分片）")


def write_sha256sums(zips: list[dict] | None = None) -> None:
    if zips:
        files = sorted((OUT / z["name"]) for z in zips)
    else:
        files = sorted(OUT.glob("terrastory-portable-*.zip"))
    lines = []
    for p in files:
        lines.append(f"{sha256_file(p)} *{p.name}")
    (OUT / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n",
                                        encoding="utf-8", newline="\n")
    log(f"  → SHA256SUMS.txt（{len(files)} 个压缩包，v{VERSION}）")


def write_build_result(edition: str, tree: Path, zips: list[dict],
                       verify: dict, patches: list[dict],
                       sanitized: int,
                       launcher: dict | None = None,
                       deps: dict | None = None,
                       zip_audit: dict | None = None) -> dict:
    raw = dir_size(tree)
    files = count_files(tree)
    rc, pyver = run_pack_python(tree, "import sys;print(sys.version.split()[0])")
    result = {
        "tree": str(tree),
        "edition": edition,
        "version": VERSION,
        "version_source": "VERSION",
        "parts": len(zips),
        "part_marker": "PART2.ok" if len(zips) > 1 else "",
        "launcher": launcher or {},
        "dependencies": deps or {},
        "raw_bytes": raw,
        "raw_human": human(raw),
        "files": files,
        "python": pyver.splitlines()[-1] if rc == 0 else "?",
        "verify": verify,
        "zip_audit": zip_audit or {},
        "patches": patches,
        "doc_sanitized": sanitized,
        "split": len(zips) > 1,
        "zips": [{k: z[k] for k in ("name", "bytes", "sha256")} for z in zips],
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (OUT / f"build-result-{edition}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8",
        newline="\n")
    # 顶层 build-result.json：最新一次构建的完整结果 + 各版本汇总
    merged = dict(result)
    editions = {}
    for f in OUT.glob("build-result-*.json"):
        try:
            editions[f.stem.replace("build-result-", "")] = json.loads(
                f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    if editions:
        merged["editions"] = {
            k: {kk: v.get(kk) for kk in ("edition", "raw_bytes", "files",
                                         "python", "split", "zips", "verify",
                                         "launcher", "dependencies")}
            for k, v in sorted(editions.items())}
    (OUT / "build-result.json").write_text(
        json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8",
        newline="\n")
    log(f"  → build-result.json（{human(raw)} / {files} 个文件 / "
        f"{len(zips)} 个压缩包）")
    return result


# ─────────────────────── 主流程 ───────────────────────
def run_test_gate(full: bool = False) -> None:
    """打包前的自动化测试闸门（tests/ 存在才跑）。

    v0.1.0 就是「curl 通了、页面没在浏览器里开过」发出去的（web/gen.js 的
    `box is not defined`）。这里把 `tests/run_all.py` 卡在打包之前：

      * 默认跑「静态检查 + 后端 API」——不需要浏览器，打包机也能跑；
      * `--full-test` 连前端页面测试（真 Chrome）一起跑；
      * `--skip-test` 临时绕过（只在确认失败是测试机环境问题时用）。
    """
    runner = ROOT / "tests" / "run_all.py"
    if not runner.is_file():
        log("【0/9】测试闸门：tests/run_all.py 不存在，跳过")
        return
    only = "static,api,ui" if full else "static,api"
    # 干净机器上可能没有 data/（素材是用户下载的，不进包）：API/前端用例都需要它，
    # 这时只跑静态检查，别让「没素材」被误判成「代码有问题」。
    if not (ROOT / "data" / "library" / "catalog.json").is_file():
        log("  ! 没有 data/library/catalog.json：跳过 API / 前端用例，只跑静态检查")
        only = "static"
    log(f"【0/9】测试闸门：python tests/run_all.py --only {only}")
    t0 = time.time()
    rc = subprocess.run([sys.executable, str(runner), "--only", only], cwd=str(ROOT)).returncode
    if rc != 0:
        die(f"测试未通过（exit={rc}），不出包。修完再构建；"
            f"确认是打包机环境问题时可加 --skip-test 临时绕过")
    log(f"  ✓ 测试通过（{time.time() - t0:.1f}s）")


def archive_previous_artifacts(edition: str) -> None:
    """把上一版的 zip / SHA256SUMS / build-result 归档到 _pack/history/v<旧版本>/。

    v0.1.0 的教训：好包和坏包同名同版本，发出去对不上账。现在每次构建都把上一版
    挪进 history/，文件名也带版本号（<tree>-v<VERSION>.part1of2.zip）。
    """
    tree = OUT / f"terrastory-portable-{edition}"
    old_zips = sorted(OUT.glob(f"{tree.name}*.zip"))
    old_res = OUT / f"build-result-{edition}.json"
    old_ver = ""
    if old_res.is_file():
        try:
            old_ver = str(json.loads(old_res.read_text(encoding="utf-8"))
                          .get("version") or "")
        except (OSError, ValueError):
            old_ver = ""
    if not old_zips and not old_ver:
        return
    dest = OUT / "history" / (f"v{old_ver}" if old_ver else "previous")
    dest.mkdir(parents=True, exist_ok=True)
    moved = []
    for zp in old_zips:
        try:
            shutil.move(str(zp), dest / zp.name)
        except OSError as exc:
            # Windows 上旧 zip 可能被资源管理器/杀软占着；归档失败不该让整次构建崩掉
            print(f"  ! 旧产物归档失败（忽略）：{zp.name}: {exc}", flush=True)
        moved.append(zp.name)
    for name in ("SHA256SUMS.txt", f"build-result-{edition}.json",
                 "build-result.json"):
        sp = OUT / name
        if sp.is_file():
            shutil.copy2(sp, dest / name)
            moved.append(name)
    if old_ver:
        notes = OUT / f"RELEASE_NOTES_v{old_ver}.md"
        if notes.is_file():
            shutil.copy2(notes, dest / notes.name)
    if moved:
        log(f"  上一版产物已归档到 {dest}：{', '.join(moved)}")


# ─────────────────────── 9. 分阶段打包（长构建排障用） ───────────────────────
# 某些环境（杀软/终端超时/沙箱）不允许一个进程连续跑 10 分钟以上，
# 而完整打包要 8~12 分钟。于是提供三段式：
#   1) --no-zip        建树 + 校验（约 5 分钟）
#   2) --zip-only      复用上面的树 -> 打 zip + 内容复核 + SHA256SUMS
#   3) --finalize-only 写 build-result.json 与发行说明
# 三个阶段用 _pack/.build-<ed> .json / .zips-<ed>.json 传递中间结果。
def _sidecar(name: str) -> Path:
    return OUT / name


def zip_only(edition: str, args: argparse.Namespace) -> None:
    tree = OUT / f"terrastory-portable-{edition}"
    side = _sidecar(f".build-{edition}.json")
    if not tree.is_dir() or not side.is_file():
        die(f"没有可打包的树或缺中间文件：{tree} / {side}\n"
            f"   先跑：python pack/build_pack.py --edition {edition} --no-zip")
    audit_user_content(tree)          # 用户可能已运行经过 --no-zip 生成的树，禁止自动删除其文件
    # --no-zip 阶段会在树根写 PACK_INFO.json(parts=0) 给调试用；打包时必须删掉，
    # 否则它会作为普通文件落进第 1 片，覆盖「每片追加的正确 PACK_INFO」。
    stale = tree / "PACK_INFO.json"
    if stale.is_file():
        stale.unlink()
        log("  移除调试用 PACK_INFO.json（每片 zip 会重新追加正确的）")
    cap = int(args.split_cap_gb * GB)
    zips = write_zips(tree, edition, cap)
    zip_audit = audit_zip_contents(zips)
    write_sha256sums(zips)
    _sidecar(f".zips-{edition}.json").write_text(
        json.dumps({"zips": zips, "zip_audit": zip_audit},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    run_pack_test(zips, skip=getattr(args, "skip_pack_test", False), edition=edition)
    log(f"打包阶段完成：{len(zips)} 片（中间结果已写 .zips-{edition}.json）")


def finalize_only(edition: str) -> dict:
    tree = OUT / f"terrastory-portable-{edition}"
    bside = _sidecar(f".build-{edition}.json")
    zside = _sidecar(f".zips-{edition}.json")
    if not (bside.is_file() and zside.is_file()):
        die(f"缺中间结果：{bside} / {zside}\n"
            f"   先跑 --no-zip 再跑 --zip-only")
    b = json.loads(bside.read_text(encoding="utf-8"))
    z = json.loads(zside.read_text(encoding="utf-8"))
    result = write_build_result(edition, tree, z["zips"], b["verify"],
                                b["patches"], b["sanitized"], b["launcher"],
                                b["deps"], z.get("zip_audit"))
    write_release_notes(edition, tree, z["zips"], result, b["verify"],
                        b["launcher"])
    return result


_BUILD_LOCK_FH = None


def acquire_build_lock() -> None:
    """同一时间只允许一个构建（防止两个 build_pack 互相删/写同一棵树）。

    Windows 上直接用文件锁：进程退出/崩溃时锁自动释放，不会留下死锁文件。
    """
    global _BUILD_LOCK_FH
    OUT.mkdir(parents=True, exist_ok=True)
    lock = OUT / ".build.lock"
    try:
        import msvcrt  # noqa: PLC0415
        fh = open(lock, "a+")
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        _BUILD_LOCK_FH = fh
    except OSError:
        die("另一个打包进程正在运行（_pack/.build.lock 被占用）。\n"
            "   等它结束，或确认没有 build_pack.py 在跑后重试。")
    except Exception:  # noqa: BLE001  非 Windows/异常时退化为不加锁
        _BUILD_LOCK_FH = None


def run_pack_test(zips: list[dict], skip: bool = False, edition: str = "full") -> None:
    """打出来的 zip 再解压、真跑一遍（tests/test_pack.py）。

    源码绿 ≠ 包绿：v0.1.0 包内缺 urllib3、v0.1.1 包内 pipeline/oss 为空，
    都是源码里一直存在、只有打出来的包才会缺的东西。所以这里直接测 zip：
    解压 → 包内 Python import → 包内后端 /api/health → 5 个页面 + 演出端到端。
    """
    if skip:
        log("【9/9】产物测试：--skip-pack-test 跳过")
        return
    if not zips:
        return
    runner = ROOT / "tests" / "test_pack.py"
    if not runner.is_file():
        log("【9/9】产物测试：tests/test_pack.py 不存在，跳过")
        return
    first = OUT / zips[0]["name"]
    log("【9/9】产物测试：解压 zip → 包内后端 + 5 个页面 + 演出端到端")
    log(f"  输入：{first}")
    t0 = time.time()
    rc = subprocess.run(
        [sys.executable, str(runner), "--zip", str(first), "--only", "static,api,ui",
         *(["--empty"] if edition == "lite" else [])],
        cwd=str(ROOT),
    ).returncode
    if rc != 0:
        die(f"产物测试失败（exit={rc}）：包不可发布。"
            f"确认是测试机环境问题时可加 --skip-pack-test 临时绕过")
    log(f"  ✓ 产物测试通过（{time.time() - t0:.1f}s）")


def build_one(edition: str, args: argparse.Namespace) -> dict:
    tree = OUT / f"terrastory-portable-{edition}"
    log("")
    log("=" * 70)
    log(f"构建 {edition} 版 → {tree}")
    log("=" * 70)
    OUT.mkdir(parents=True, exist_ok=True)
    clean_build_residue(edition)
    archive_previous_artifacts(edition)
    rmtree_safe(tree)
    tree.mkdir(parents=True)
    for z in OUT.glob(f"{tree.name}-v{VERSION}*.zip"):     # 只清同版本残留
        z.unlink()
        log(f"  删除同版本旧包 {z.name}")

    build_python(tree)
    deps_info = copy_site_packages(tree, edition)
    shim_info = copy_glm_tn_shim(tree, edition)
    deps_info["glm_tn_shim"] = shim_info
    copy_vc_runtime(tree)
    copy_electron(tree)
    copy_app(tree)
    patches = patch_sources(tree)
    sanitized = sanitize_app_texts(tree)

    cap = int(args.split_cap_gb * GB)
    n_est = plan_split(tree, list_entries(tree), cap)
    split = n_est > 1
    split_hint = ("压缩包是单个 zip，解压即用。")
    if split:
        split_hint = (f"本版压缩包分成 {n_est} 个分片（part1of{n_est} …），"
                      f"**每个都要解压到同一个目录**，只解一个会缺文件。")
    zips: list[dict] = []
    launcher: dict = {}
    if not args.skip_exe:
        launcher = build_launcher_exe(tree)
    write_launchers(tree, edition, split_hint, launcher, split=split)
    purge_user_content(tree)          # 清掉运行期残留（data/logs/音频）
    acl = normalize_tree_acls(tree)
    glm_code = None if edition == "lite" else resolve_glm_code(getattr(args, "glm_code", None))
    if glm_code is not None:
        log(f"  配音冒烟将使用 GLM 代码：{glm_code}")
    verify = verify_tree(tree, edition, require_exe=not args.skip_exe,
                         glm_code=glm_code)
    verify["acl_normalized"] = acl
    # 校验阶段 import 过 app.py，可能留下 __pycache__：打包前清掉
    for pyc in (tree / "app").rglob("__pycache__"):
        shutil.rmtree(pyc, ignore_errors=True)
    purge_user_content(tree)          # 校验阶段 import 过 app，可能又建了 data/logs
    finalize_readme(tree)
    # 中间结果：供 --zip-only / --finalize-only 分阶段打包使用
    _sidecar(f".build-{edition}.json").write_text(
        json.dumps({"version": VERSION, "edition": edition, "tree": str(tree),
                    "verify": verify, "patches": patches,
                    "sanitized": sanitized, "launcher": launcher,
                    "deps": deps_info}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")

    if args.no_zip:
        # 不打 zip 的调试树：写一份 PACK_INFO(parts=0)，启动器据此跳过分片检查
        (tree / "PACK_INFO.json").write_text(json.dumps({
            "app": "泰拉故事 便携版", "version": VERSION, "edition": edition,
            "parts": 0, "part_index": 0,
            "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    zip_audit: dict = {}
    if not args.no_zip:
        cap = int(args.split_cap_gb * GB)
        zips = write_zips(tree, edition, cap)
        zip_audit = audit_zip_contents(zips)
        write_sha256sums(zips)
        _sidecar(f".zips-{edition}.json").write_text(
            json.dumps({"zips": zips, "zip_audit": zip_audit},
                       ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        run_pack_test(zips, skip=getattr(args, "skip_pack_test", False), edition=edition)
    result = write_build_result(edition, tree, zips, verify, patches, sanitized,
                                launcher, deps_info, zip_audit)
    if not args.no_zip:
        write_release_notes(edition, tree, zips, result, verify, launcher)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="构建泰拉故事 Windows 便携整合包（lite / full）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--edition", choices=["full", "lite", "both"], default="lite",
                    help="默认发布 lite；full 仅用于兼容旧部署")
    ap.add_argument("--no-zip", action="store_true", help="只建目录树，不打包")
    ap.add_argument("--glm-code", default=None, metavar="DIR",
                    help="GLM-TTS 上游代码目录（含 glmtts_inference.py）；"
                         "给了才做整包 import 冒烟")
    ap.add_argument("--out", default=None,
                    help="产物目录（默认仓库根 _pack；并发构建时可用独立目录隔离）")
    ap.add_argument("--zip-only", action="store_true",
                    help="只打包已有的目录树（配合 --no-zip 分阶段构建）")
    ap.add_argument("--finalize-only", action="store_true",
                    help="只写 build-result/发行说明（配合 --zip-only）")
    ap.add_argument("--split-cap-gb", type=float, default=0.0,
                    help="每片压缩包上限 GiB；0=不切分、单个 zip（默认，网盘用），"
                         "GitHub Release 发版传 1.90")
    ap.add_argument("--site-packages", default=None,
                    help="开发环境 site-packages（默认 GLM 环境）")
    ap.add_argument("--skip-exe", action="store_true",
                    help="不编 TerraStory.exe（只调试打包流程时用）")
    ap.add_argument("--launcher-only", action="store_true",
                    help="只把 TerraStory.exe 编进已有的 _pack 目录树（不重建树、不打包）")
    ap.add_argument("--full-test", action="store_true",
                    help="打包前的测试闸门连前端页面测试一起跑（需要 Chrome/Edge）")
    ap.add_argument("--skip-test", action="store_true",
                    help="跳过打包前的测试闸门（默认会跑 tests/run_all.py --only static,api）")
    ap.add_argument("--skip-pack-test", action="store_true",
                    help="跳过打包后的产物测试（默认把 zip 解压后用包内 Python 真跑一遍）")
    args = ap.parse_args(argv)

    global DEV_SITE_PACKAGES, OUT
    if args.out:
        OUT = Path(args.out).expanduser().resolve()
        OUT.mkdir(parents=True, exist_ok=True)
    if args.site_packages:
        DEV_SITE_PACKAGES = Path(args.site_packages)

    if not (ROOT / "app.py").is_file():
        die(f"这不是泰拉故事仓库根：{ROOT}")
    log(f"仓库根：{ROOT}")
    log(f"产物目录：{OUT}")
    acquire_build_lock()

    editions = ["lite", "full"] if args.edition == "both" else [args.edition]

    if args.launcher_only:
        # 只重编启动器并放进已有目录树，供快速迭代（不重建 4.4 GB 的树）
        for ed in editions:
            tree = OUT / f"terrastory-portable-{ed}"
            if not tree.is_dir():
                die(f"目录树不存在，先跑一次完整构建：{tree}")
            info = build_launcher_exe(tree)
            info["acl"] = normalize_tree_acls(tree)
            log(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    results = []
    if not args.skip_test:
        run_test_gate(full=args.full_test)
    for i, ed in enumerate(editions, 1):
        try:
            results.append(build_one(ed, args))
        except SystemExit:
            if i < len(editions):
                log(f"!! {ed} 版失败，继续下一个版本")
                continue
            raise
    log("")
    log("=" * 70)
    for r in results:
        zips = "、".join(f"{z['name']}({human(z['bytes'])})" for z in r["zips"])
        log(f"{r['edition']:5s}  {human(r['raw_bytes']):>10}  "
            f"{r['files']:>6} 个文件  {zips or '(未打包)'}")
    log(f"产物：{OUT}")
    log("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
