"""全局路径与常量。

约定：本仓库只放代码，`data/` 下全部是生成物/镜像，.gitignore 排除。
外部依赖（GLM 权重、参考音频、Python 环境）在 F:\\commuting 下，只读引用。
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 独立运行环境不与 data、模型或主程序的 Python 混放。
ENGINE_ROOT = (ROOT.parent / "engines" if ROOT.name == "app" and
               (ROOT.parent / "runtime" / "python").is_dir() else ROOT / "_extra" / "engines")

# ---- 本仓库产物 ----
DATA = ROOT / "data"
LIBRARY = DATA / "library"          # 剧情目录 + 章节 + 演出数据（镜像）
SCENE = LIBRARY / "scene"           # 章节正文 <id>.json
MEDIA = LIBRARY / "media"           # 图文/演出数据 <id>.<hash>.json
VOICES = DATA / "voices"            # 参考音频库 <charId>.wav / .txt
CAST = DATA / "cast"                # 配音计划 <sceneId>.json
AUDIO = DATA / "audio"              # 生成音频 <sceneId>/<lineHash>.wav
WEB = ROOT / "web"

# ---- 外部只读依赖 ----
COMMUTING = Path("F:/commuting")
GLM_HOME = COMMUTING / "audiobook_tool" / "_explore" / "overnight_tts"
GLM_HOME = Path(os.getenv("TERRASTORY_GLM_HOME") or GLM_HOME)
GLM_CODE = GLM_HOME / "code_glm"
GLM_WEIGHTS = GLM_HOME / "weights" / "glm_tts"
PY_GLM = COMMUTING / "envs" / "glm" / "Scripts" / "python.exe"

REF_CANDIDATES = COMMUTING / "audiobook_tool" / "reference_audio" / "candidates"
REF_PERICLA = REF_CANDIDATES / "perlica_best1.wav"

# ---- 数据源（公开） ----
SITE = "https://terra-library.pages.dev"
ASSET_REPOS = {
    "ArknightsAssets/ArknightsAssets2": {
        "voice": "c57e3fb507ca6e8614d2afbcbc189665e41ff0a4",
    },
}
GAMEDATA_RAW = (
    "https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master"
)

# ---- 播放器 ----
SAMPLE_RATE = 24000                # GLM 输出 24k
MAX_CHARS_PER_LINE = 60            # 单句配音超长时切分
