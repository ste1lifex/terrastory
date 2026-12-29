#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一键把 `data/` 备齐（首启素材下载）。

    python pipeline/bootstrap.py                  # 全量：library → assets → voices → sim → 索引 → 缩略图
    python pipeline/bootstrap.py --only library,indexes
    python pipeline/bootstrap.py --only assets,simdata --with-expressions  # 包括全部拆分表情
    python pipeline/bootstrap.py --check          # 只体检：缺什么、各占多大
    python pipeline/bootstrap.py --only thumbs --force     # 强制重做某一步

设计要点（对着 `pipeline/fetch_*.py`、`build_*.py` 复用，**不重写任何抓取逻辑**）：

1. **可断点续传**：每一步完成后写 `data/_bootstrap.json`（步骤名 / 完成时间 / 文件数 / 体积 /
   实际执行的命令）。重跑时「状态说完成 + 关键产物还在」就跳过；产物被人删了就自动重做。
   抓取脚本自己也是断点续跑的（已存在的文件跳过），所以中途断了直接重跑即可。
2. **限流**：抓取脚本自带 `--workers / --min-interval / --cooldown`，这里把默认值调保守
   （见 `--workers` / `--interval`），并在步骤间留一点间隔，别把 CDN 打急眼。
3. **进度**：子进程输出实时转发（不缓冲），每步前后各打一行标题 + 体积增量。
4. **失败可重试**：`--retries`（默认 2）在「网络类」失败上自动重试同一命令；
   网络/磁盘问题都翻成人话，不甩 traceback。

退出码：0 = 全部完成；1 = 有步骤失败；2 = 体检发现缺失（--check）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DATA = ROOT / "data"
STATE_PATH = DATA / "_bootstrap.json"
LOG_PATH = DATA / "_bootstrap.log"

MB = 1024 ** 2
GB = 1024 ** 3
STATE_VERSION = 1

# 旧版的完成记录只看目录是否存在，漏掉了不在 CDN 常用目录里的剧情音效。
_AUDIO_STEPS = {"story", "assets", "simdata"}


def _audio_table_digest() -> str | None:
    try:
        with (DATA / "story" / "story_variables.json").open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    except OSError:
        return None


# 各块「做完了应该有多大」的量级（只用于磁盘预估和体检的「偏小」提醒，不是硬校验）
SIZE_HINT = {
    "reading": 440 * MB,
    "library": 1.16 * GB,
    # 演出引擎要的剧本原文（data/story，约 2000 份 / 62 MB）。它和章节正文是
    # 两套数据，发布链路以前漏了这一步 → 便携包进演出就 `text 404`。
    "story": 70 * MB,
    "assets": 7.01 * GB,
    # 参考音色是 400 多个 24kHz 单声道 wav（全量约 110 MB）+ 文本/缓存，
    # **不是** 3.5 GB —— 旧口径把开发机 data/voices/.cache 里的
    # faster-whisper 模型（2.9 GB）也算进去了，结果首启进度永远卡在 70%。
    "voices": 0.20 * GB,
    "simdata": 4.0 * MB,
    "search_index": 21 * MB,
    "pinyin_index": 0.30 * MB,
    "thumbs": 22 * MB,
}

# 网络类失败的指纹：命中就提示「网络」并自动重试
NET_PAT = re.compile(
    r"(ConnectionError|ConnectionResetError|Max retries|RemoteDisconnected|"
    r"Temporary failure in name resolution|getaddrinfo|SSLError|SSL:|"
    r"timed out|TimeoutError|HTTP Error 429|HTTP Error 5\d\d|"
    r"EOF occurred|IncompleteRead|URLError|ProxyError|ECONNRESET|ETIMEDOUT)",
    re.I,
)
DISK_PAT = re.compile(r"(No space left|磁盘|Errno 28|ENOSPC)", re.I)


def human(n: float) -> str:
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} B" if u == "B" else f"{n:.2f} {u}"
        n /= 1024
    return f"{n:.2f} TB"


def dir_stat(path: Path, skip_top: tuple[str, ...] = ()) -> tuple[int, int]:
    """(文件数, 字节数)。不算目录项，符号链接失败就跳过。

    ``skip_top`` 只跳过 path 的顶层子目录（如 data/voices/.cache 里的
    faster-whisper 模型），不算进「这一步该多大」。
    """
    if not path.exists():
        return 0, 0
    if path.is_file():
        try:
            return 1, path.stat().st_size
        except OSError:
            return 0, 0
    files = 0
    size = 0
    for base, dirs, names in os.walk(path):
        if skip_top and Path(base) == path:
            dirs[:] = [d for d in dirs if d not in skip_top]
        for f in names:
            try:
                size += os.path.getsize(os.path.join(base, f))
                files += 1
            except OSError:
                pass
    return files, size


def count_glob(path: Path, pattern: str) -> int:
    if not path.is_dir():
        return 0
    return sum(1 for _ in path.glob(pattern))


def disk_free(path: Path) -> int:
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return -1


# ---------------------------------------------------------------- 状态文件
def load_state() -> dict:
    if not STATE_PATH.is_file():
        return {"version": STATE_VERSION, "steps": {}}
    try:
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(st, dict) or st.get("version") != STATE_VERSION:
            return {"version": STATE_VERSION, "steps": {}, "note": "旧版状态，已忽略"}
        st.setdefault("steps", {})
        return st
    except (OSError, ValueError):
        # 状态文件坏了就当没做过 —— 抓取脚本本身幂等，重跑安全
        return {"version": STATE_VERSION, "steps": {}, "note": "状态文件损坏，已重置"}


def save_state(state: dict) -> None:
    state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state.setdefault("created", state["updated"])
    state["python"] = f"{sys.version.split()[0]} ({sys.executable})"
    state["root"] = str(ROOT)
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- 步骤定义
@dataclass
class Step:
    name: str
    title: str
    cmds: list[list[str]]
    # 关键产物：全都在 => 这一步「有东西」（缺一个就算没做完）
    keys: list[str] = field(default_factory=list)
    short: str = ""
    note: str = ""

    def key_paths(self) -> list[Path]:
        return [DATA / k for k in self.keys]


def _py(rel: str, *args: str) -> list[str]:
    """一条「用当前解释器跑仓库脚本」的命令。"""
    return [sys.executable, str(ROOT / rel), *args]


def build_steps(args: argparse.Namespace) -> list[Step]:
    workers = str(max(1, args.workers))
    interval = str(args.interval)
    portraits = ["--with-expressions"] if getattr(args, "with_expressions", False) else []
    steps = [
        Step(
            name="library",
            title="剧情库（目录 / 章节正文 / 演出数据）",
            short="剧情库",
            cmds=[_py("pipeline/fetch_library.py",
                      "--what", "all", "--workers", str(min(int(workers), 24)))],
            keys=["library/catalog.json", "library/scene", "library/media"],
        ),
        Step(
            name="story",
            title="演出剧本原文（data/story）",
            short="演出剧本",
            # 剧本是小文件（~20 KB×2000），源是 GitHub raw / 镜像，不走 CDN
            # 那套 0.12s 全局节流；脚本默认 0.05s，全量约 2 分钟。
            cmds=[_py("pipeline/fetch_story_text.py",
                      "--workers", str(min(int(workers), 8)))],
            keys=["story"],
            # 只下「本地已镜像章节引用的」约 2000 份；从 ArknightsGamedata 拉，
            # 和章节正文（library）不是一回事，漏了就会 text 404。
            note="演出回放要读剧本 DSL；按本地章节清单补，已下载的跳过",
        ),
        Step(
            name="assets",
            title="立绘 / 背景 / CG / 音频（PRTS CDN）",
            short="立绘与音频",
            cmds=[
                _py("pipeline/fetch_assets.py", "--meta",
                    "--min-interval", interval),
                _py("pipeline/fetch_assets.py",
                    "--all-chars", *portraits, "--batch", "300",
                    "--require-complete", "--allow-upstream-missing",
                    "--workers", str(min(int(workers), 6)),
                    "--min-interval", interval, "--cooldown", "45"),
                _py("pipeline/fetch_assets.py", "--all",
                    "--require-complete", "--allow-upstream-missing",
                    "--workers", str(min(int(workers), 6)),
                    "--min-interval", interval, "--cooldown", "45"),
                _py("pipeline/fetch_assets.py", "--old-cg"),
            ],
            keys=["assets/character.json", "assets/manifest.json",
                  "assets/characters", "assets/background", "assets/images",
                  "assets/audio"],
            note="CDN 会限流；这一步最慢，断了重跑会跳过已下载的",
        ),
        Step(
            name="voices",
            title="参考音色（PRTS voice_cn）",
            short="参考音色",
            cmds=[
                _py("pipeline/fetch_voices.py",
                    "--workers", str(min(int(workers), 8))),
                # 旁白 / NPC 池的三个固定音色（_npc + 两个管理员）不在干员
                # 语音里：成品放在公共仓 seed，首启下载（包里不许带音频）。
                _py("pipeline/fetch_reserved_voices.py"),
                _py("pipeline/build_name_map.py"),
            ],
            keys=["voices", "voices/aliases.json"],
        ),
        Step(
            name="simdata",
            title="演出数据表 sim-data.json",
            short="演出数据",
            cmds=[_py("pipeline/build_sim_data.py",
                      "--out", str(DATA / "sim" / "sim-data.json"))],
            keys=["sim/sim-data.json"],
        ),
        Step(
            name="search_index",
            title="搜索索引",
            short="搜索索引",
            cmds=[_py("pipeline/build_search_index.py")],
            keys=["search_index.json.gz", "search_index.meta.json"],
        ),
        Step(
            name="pinyin_index",
            title="拼音索引（先把名字映射表算出来）",
            short="拼音索引",
            cmds=[
                _py("pipeline/build_name_map.py"),
                _py("pipeline/build_pinyin_index.py"),
            ],
            keys=["pinyin_index.json.gz", "pinyin_index.meta.json",
                  "voices/name_map.json"],
        ),
        Step(
            name="thumbs",
            title="立绘缩略图",
            short="立绘缩略图",
            cmds=[_py("pipeline/build_thumbs.py", "--jobs",
                      str(max(1, min(8, os.cpu_count() or 4))))],
            keys=["thumbs/index.json"],
            note="需要 data/assets/characters 已下完",
        ),
    ]

    if not getattr(args, "text_only", False):
        # 音色步骤会自行建立映射。纯演出用户没有参考音色时，拼音索引无需生成映射。
        if not (DATA / "voices" / "aliases.json").exists():
            pinyin = next(s for s in steps if s.name == "pinyin_index")
            pinyin.title = "拼音索引"
            pinyin.cmds = [_py("pipeline/build_pinyin_index.py")]
            pinyin.keys.remove("voices/name_map.json")
        return steps
    # 独立记录，不能让纯文本下载的完成标记跳过后续演出数据下载。
    text = Step(
        name="reading", title="下载剧情正文与目录", short="正文",
        cmds=[_py("pipeline/fetch_library.py", "--what", "reading",
                  "--workers", str(min(int(workers), 24)))],
        keys=["library/catalog.json", "library/scene"],
    )
    search, pinyin = (next(s for s in steps if s.name == key) for key in ("search_index", "pinyin_index"))
    # 拼音索引可以直接从剧情标题和发言人建立，无需下载角色表、参考音色。
    pinyin.title = "拼音索引"
    pinyin.cmds = [_py("pipeline/build_pinyin_index.py")]
    pinyin.keys.remove("voices/name_map.json")
    return [text, search, pinyin]


ALIASES = {
    "indexes": ["search_index", "pinyin_index"],
    "index": ["search_index", "pinyin_index"],
    "索引": ["search_index", "pinyin_index"],
    "sim": ["simdata"],
    "sim-data": ["simdata"],
    "thumb": ["thumbs"],
    "all": None,          # 展开成全部
}


def resolve_only(raw: str, all_names: list[str]) -> list[str]:
    """--only 支持逗号分隔、别名、以及 `all`。"""
    picked: list[str] = []
    for tok in re.split(r"[,，\s]+", raw or ""):
        tok = tok.strip().lower()
        if not tok:
            continue
        if tok in ALIASES:
            group = ALIASES[tok]
            picked.extend(all_names if group is None else group)
            continue
        matches = [n for n in all_names if n == tok]
        if not matches:
            raise SystemExit(
                f"未知的步骤名: {tok}\n可选: {', '.join(all_names)}"
                f"（别名: indexes / sim / thumb / all）"
            )
        picked.extend(matches)
    # 去重且保持 STEPS 的定义顺序，保证依赖顺序正确
    return [n for n in all_names if n in set(picked)]


# ---------------------------------------------------------------- 体检
def probe_step(step: Step) -> dict:
    """量体积 + 数文件 + 关键产物齐不齐。"""
    info = {"keys": [], "missing": [], "files": 0, "bytes": 0, "extra": []}
    for rel in step.keys:
        p = DATA / rel
        ok = p.exists() and (p.is_dir() or p.stat().st_size > 0)
        files, size = dir_stat(p)
        info["keys"].append({"path": rel, "ok": ok, "files": files, "bytes": size})
        if not ok:
            info["missing"].append(rel)
    # 体积按「步骤自己的目录」来算，而不是把 keys 加起来（会重复算/漏算）
    for rel in step_roots(step.name):
        # .cache 里是 charword_table / faster-whisper 之类的中间物，不参与体积口径
        skip = (".cache",) if step.name == "voices" else ()
        f, b = dir_stat(DATA / rel, skip_top=skip)
        info["files"] += f
        info["bytes"] += b
    return info


def step_roots(name: str) -> list[str]:
    """每步的「体积口径」——只算这步真正新增的东西，避免重复累计。"""
    return {
        "reading": ["library/scene", "library/catalog.json"],
        "library": ["library"],
        "story": ["story"],
        "assets": ["assets"],
        "voices": ["voices"],
        "simdata": ["sim"],
        "search_index": [],          # 文件在 data/ 根下，单独算
        "pinyin_index": [],
        "thumbs": ["thumbs"],
    }.get(name, [])


def measure(step: Step) -> dict:
    info = probe_step(step)
    if step.name == "search_index":
        f, b = dir_stat(DATA / "search_index.json.gz")
        f2, b2 = dir_stat(DATA / "search_index.meta.json")
        info["files"], info["bytes"] = f + f2, b + b2
    elif step.name == "pinyin_index":
        f, b = dir_stat(DATA / "pinyin_index.json.gz")
        f2, b2 = dir_stat(DATA / "pinyin_index.meta.json")
        f3, b3 = dir_stat(DATA / "voices" / "name_map.json")
        info["files"], info["bytes"] = f + f2 + f3, b + b2 + b3
    elif step.name == "voices":
        info["extra"].append(
            f"{count_glob(DATA / 'voices', '*.wav')} 条参考音色")
    elif step.name == "story":
        n = sum(1 for _ in (DATA / "story").rglob("*.txt")) if (DATA / "story").is_dir() else 0
        info["extra"].append(f"{n} 份剧本原文")
    elif step.name == "assets":
        info["extra"].append(
            f"{count_glob(DATA / 'assets' / 'characters', '*')} 组立绘")
    elif step.name == "library":
        info["extra"].append(
            f"{count_glob(DATA / 'library' / 'scene', '*.json')} 章正文")
    elif step.name == "thumbs":
        info["extra"].append(
            f"{count_glob(DATA / 'thumbs', '*.webp')} 张缩略图")
    return info


def _with_expressions(step: Step) -> bool:
    return step.name == "assets" and any("--with-expressions" in cmd for cmd in step.cmds)


def _portrait_check() -> dict[str, tuple[int, int]]:
    """只在显式 --check 时逐张核验，复用下载器的本地缓存查找顺序。"""
    from pipeline import fetch_assets

    assets = DATA / "assets"
    try:
        meta = json.loads((assets / "character.json").read_text("utf-8"))
        if not isinstance(meta, dict) or not meta:
            return {}
        needs = fetch_assets.all_characters(meta, with_expressions=True)
    except (OSError, ValueError, AttributeError, TypeError):
        return {}
    counts = fetch_assets.portrait_stats(needs, assets=assets)
    return {cat: (r["available"], r["required"]) for cat, r in counts.items()}


def remaining_bytes(step: Step, info: dict) -> int:
    """续传和修复只估算尚缺的资源。重建索引仍需为新文件留空间。"""
    size = SIZE_HINT.get(step.name, 0)
    if _with_expressions(step):
        size += 0.4 * GB  # 量级预估，仅全量拆分表情模式计入
    if step.name in ("reading", "library", "story", "assets", "voices"):
        size -= info["bytes"]
    return max(0, int(size))


def meta_of(name: str) -> dict:
    p = DATA / f"{name}.meta.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def disp_w(s: str) -> int:
    """终端显示宽度：CJK/全角算 2 列。"""
    import unicodedata
    w = 0
    for ch in s:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - disp_w(s))


def health_of(step: Step, info: dict) -> str:
    """只看盘上有没有东西 —— 状态文件只是「谁下的」，不代表是否完整。"""
    if info["missing"] or not info["bytes"]:
        return "missing"
    hint = SIZE_HINT.get(step.name, 0)
    if hint and info["bytes"] < hint * 0.4:
        return "short"
    return "ok"


def cmd_check(steps: list[Step], state: dict) -> int:
    print()
    print("泰拉故事 · 素材体检")
    print("=" * 78)
    print(f"  项目根 : {ROOT}")
    print(f"  Python : {sys.version.split()[0]}  {sys.executable}")
    free = disk_free(ROOT)
    print(f"  空闲盘 : {human(free) if free >= 0 else '未知'}")
    print()

    records = state.get("steps", {})
    print("  " + pad("块", 14) + pad("状态", 10) + pad("体积", 12)
          + pad("文件数", 9) + "说明")
    print("  " + "-" * 74)
    bad: list[Step] = []
    total_bytes = 0
    total_files = 0
    for step in steps:
        info = measure(step)
        total_bytes += info["bytes"]
        total_files += info["files"]
        st = health_of(step, info)
        if step.name == "assets":
            portraits = _portrait_check()
            if portraits:
                bodies, total = portraits["character"]
                faces, all_faces = portraits["expression"]
                info["extra"].append(f"立绘 {bodies}/{total}，表情 {faces}/{all_faces}")
                if st == "ok" and (bodies < total or (_with_expressions(step) and faces < all_faces)):
                    st = "short"
            elif st == "ok":
                st = "short"
                info["extra"].append("无法核对角色表")
        rec = records.get(step.name) or {}
        if st == "missing":
            label = "❌ 缺失"
            bad.append(step)
        elif st == "short":
            label = "⚠️ 偏少"
            bad.append(step)
        else:
            label = "✅ 完整"
        hint = "、".join(info["extra"])
        if st == "ok" and not rec.get("done"):
            hint = (hint + "（文件已在，非本脚本下载）").strip()
        if st == "missing":
            hint = "缺 " + info["missing"][0]
        print("  " + pad(step.short or step.title, 14) + pad(label, 10)
              + pad(human(info["bytes"]), 12) + pad(str(info["files"]), 9)
              + hint)
        if len(info["missing"]) > 1:
            print("  " + " " * 14 + "还缺: " + ", ".join(info["missing"][1:]))

    print("  " + "-" * 74)
    print("  " + pad("合计", 24) + pad(human(total_bytes), 12)
          + pad(str(total_files), 9))
    print()

    for name, label in (("search_index", "搜索索引"), ("pinyin_index", "拼音索引")):
        m = meta_of(name)
        if m:
            print(f"  {label}：建于 {m.get('builtAt', '?')}")
            print(f"    {json.dumps(m.get('stats', {}), ensure_ascii=False)[:100]}")
    print()

    audio_f, audio_b = dir_stat(DATA / "audio")
    if audio_f:
        print(f"  另有 data/audio {human(audio_b)}：{audio_f} 个已生成的配音 wav，"
              f"属使用产物，不在下载范围")
        print()

    done_n = sum(1 for s in steps if (records.get(s.name) or {}).get("done"))
    print(f"  bootstrap 登记：{done_n}/{len(steps)} 步做过"
          f"（{STATE_PATH.name} 不存在或未登记不影响使用，只看文件在不在）")
    print()

    if bad:
        names = ",".join(s.name for s in bad)
        print("结论：还缺素材。补齐请跑：")
        extra = " --with-expressions" if any(_with_expressions(s) for s in bad) else ""
        print(f"  python pipeline/bootstrap.py --only {names}{extra} --force")
        print("（断网/关窗口都没关系，重跑会接着下；详情看 data/_bootstrap.log）")
        return 2
    print("结论：素材齐全，可以直接用。")
    if free >= 0 and free < 5 * GB:
        print(f"提醒：空闲磁盘只剩 {human(free)}，生成配音时可能不够。")
    return 0


# ---------------------------------------------------------------- 执行
class Runner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.log_fh = None
        self.started = time.time()
        self.updated_assets = False

    # ---- 输出 ----
    def echo(self, line: str = "") -> None:
        print(line, flush=True)
        if self.log_fh is not None:
            try:
                self.log_fh.write(line + "\n")
                self.log_fh.flush()
            except OSError:
                pass

    def header(self, step: Step, i: int, n: int) -> None:
        self.echo()
        self.echo("=" * 74)
        self.echo(f"〔{i}/{n}〕{step.title}   [{step.name}]")
        if step.note:
            self.echo(f"  提示：{step.note}")
        self.echo("=" * 74)

    def close_log(self) -> None:
        if self.log_fh is not None:
            try:
                self.log_fh.close()
            finally:
                self.log_fh = None

    # ---- 子进程 ----
    def run_cmd(self, cmd: list[str], label: str) -> tuple[int, str]:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"]
                                         if env.get("PYTHONPATH") else "")
        self.echo(f"  $ {label}")
        tail: list[str] = []
        t0 = time.time()
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(ROOT), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
        except OSError as e:
            self.echo(f"  !! 起不来子进程：{e}")
            return 127, f"{e}"
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            self.echo("  " + line if line else "")
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)
        code = proc.wait()
        self.echo(f"  → 退出码 {code}，用时 {time.time() - t0:.0f}s")
        return code, "\n".join(tail)

    # ---- 一步 ----
    def step_done_already(self, step: Step, state: dict) -> tuple[bool, str]:
        rec = state.get("steps", {}).get(step.name) or {}
        if not rec.get("done"):
            return False, "没记录"
        if _with_expressions(step) and not rec.get("with_expressions"):
            return False, "需要补齐拆分表情"
        if step.name == "simdata" and self.updated_assets:
            return False, "本次补充了素材，需刷新演出索引"
        if step.name in _AUDIO_STEPS:
            digest = _audio_table_digest()
            if not digest or rec.get("story_audio_sha256") != digest:
                return False, "需要按剧本音频变量表重新核对"
        info = probe_step(step)
        if info["missing"]:
            return False, f"重做（产物被删了：{info['missing'][0]}）"
        return True, f"{rec.get('done_at', '?')} 完成，{rec.get('files', 0)} 个文件"

    def run_step(self, step: Step, i: int, n: int, state: dict) -> bool:
        done, why = self.step_done_already(step, state)
        force = step.name in self.args.force_steps
        if done and not force:
            self.echo(f"✓ {step.name}：跳过（{why}）")
            return True

        self.header(step, i, n)
        before = measure(step)
        free = disk_free(ROOT)
        need = remaining_bytes(step, before)
        if free >= 0 and free < need * 0.5 + 200 * MB:
            self.echo(f"  !! 磁盘快满了：这一步大约还要 {human(need)}，"
                      f"现在只剩 {human(free)}。")
            self.echo("     清理一下磁盘（data/ 里删掉不用的 audio 也行）再重跑。")
            return False

        for cmd in step.cmds:
            label = " ".join([Path(cmd[0]).name] + cmd[1:])
            for attempt in range(1, self.args.retries + 2):
                if attempt > 1:
                    self.echo(f"  ↻ 第 {attempt - 1} 次重试（{label}）…")
                    time.sleep(3 * (attempt - 1))
                code, tail = self.run_cmd(cmd, label)
                if code == 0:
                    break
                net = bool(NET_PAT.search(tail))
                disk = bool(DISK_PAT.search(tail))
                if net and attempt <= self.args.retries:
                    self.echo("  （网络错误，稍后重试；已下载的部分不会丢）")
                    continue
                if disk:
                    self.echo()
                    self.echo("  ✗ 写盘失败：磁盘空间不够。")
                    self.echo(f"     这一步需要约 {human(SIZE_HINT.get(step.name, 0))}，"
                              f"当前剩余 {human(disk_free(ROOT))}。")
                    self.echo("     清理后直接重跑本命令即可（已完成的会跳过）。")
                    return False
                if net:
                    self.echo()
                    self.echo("  ✗ 网络连不上。已下载的部分都保留了，恢复网络后重跑会接着下。")
                    self.echo("     需要能访问：https://terra-library.pages.dev  "
                              "https://torappu.prts.wiki")
                    self.echo("     如果你在国内网络环境，可先挂代理；抓取脚本自带限流重试。")
                else:
                    self.echo()
                    self.echo(f"  ✗ 这一步失败了（{label}，退出码 {code}）。")
                    self.echo("     上面最后几行输出就是原因；修好后重跑本命令会从断点继续。")
                return False
        after = measure(step)
        rec = {
            "done": True,
            "done_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "seconds": round(time.time() - self.started, 1),
            "files": after["files"],
            "bytes": after["bytes"],
            "commands": [" ".join([Path(c[0]).name] + c[1:]) for c in step.cmds],
            "warnings": [],
        }
        if step.name in _AUDIO_STEPS:
            rec["story_audio_sha256"] = _audio_table_digest()
        if step.name in ("assets", "simdata"):
            self.updated_assets = step.name == "assets"
        if _with_expressions(step):
            try:
                report = json.loads((DATA / "assets" / "coverage_characters.json").read_text("utf-8"))
                rec["with_expressions"] = (report.get("with_expressions") is True
                                           and not report["per_category"].get("expression", {}).get("missing"))
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                rec["with_expressions"] = False
            if not rec["with_expressions"]:
                rec["warnings"].append("部分表情尚未补齐，暂用原立绘。重跑可续传。")
        if after["bytes"] < SIZE_HINT.get(step.name, 0) * 0.4 and step.name in (
                "library", "story", "assets", "voices", "thumbs"):
            rec["warnings"].append(
                f"体积 {human(after['bytes'])} 明显小于预期 "
                f"{human(SIZE_HINT.get(step.name, 0))}，可能只下到了一部分")
        delta = after["bytes"] - before["bytes"]
        state.setdefault("steps", {})[step.name] = rec
        save_state(state)
        self.echo()
        self.echo(f"✓ {step.name} 完成：{after['files']} 个文件 / "
                  f"{human(after['bytes'])}（本次增加 {human(max(delta, 0))}）")
        for w in rec["warnings"]:
            self.echo(f"  ⚠️ {w}")
        return True

    # ---- 全部 ----
    def run(self, steps: list[Step]) -> int:
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            self.log_fh = open(LOG_PATH, "a", encoding="utf-8")
            self.log_fh.write(
                f"\n\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} "
                f"bootstrap {','.join(s.name for s in steps)} =====\n")
        except OSError:
            self.log_fh = None

        state = load_state()
        self.echo("泰拉故事 · 首启准备（素材下载 + 本地索引）")
        self.echo(f"  根目录   : {ROOT}")
        self.echo(f"  Python   : {sys.version.split()[0]} {sys.executable}")
        self.echo(f"  空闲磁盘 : {human(disk_free(ROOT))}")
        self.echo(f"  计划步骤 : {' → '.join(s.name for s in steps)}")
        if self.log_fh:
            self.echo(f"  详细日志 : {LOG_PATH}")

        # 事前一次性算清楚「还差多少」，不够就别开始
        need = 0
        for s in steps:
            if s.name not in self.args.force_steps and self.step_done_already(s, state)[0]:
                continue
            need += remaining_bytes(s, measure(s))
        free = disk_free(ROOT)
        if free >= 0 and need and free < need * 0.9:
            self.echo()
            self.echo(f"!! 磁盘空间不够：这些步骤大约需要 {human(need)}，"
                      f"当前只剩 {human(free)}。")
            self.echo("   建议先清理磁盘，或分几次跑（--only library / --only assets …）。")
            return 1

        n = len(steps)
        ok = True
        for i, s in enumerate(steps, 1):
            if not self.run_step(s, i, n, state):
                ok = False
                self.echo()
                self.echo(f"停在第 {i} 步（{s.name}）。已完成的步骤都记在 "
                          f"{STATE_PATH.name}，重跑会跳过它们。")
                break
            if i < n:
                time.sleep(1.0)          # 步骤之间喘口气，别让 CDN 觉得被扫
        if ok:
            self.echo()
            self.echo("=" * 74)
            self.echo("全部完成 ✓　现在可以直接启动应用。")
            self.echo("=" * 74)
            self.echo("（--check 可随时体检；data/_bootstrap.json 记录了每一步的完成情况）")
        self.close_log()
        return 0 if ok else 1


# ---------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="首启素材下载：把 data/ 备齐（可断点续传 / 限流 / 可重试）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例：\n"
               "  python pipeline/bootstrap.py              # 全量\n"
               "  python pipeline/bootstrap.py --check      # 只体检\n"
               "  python pipeline/bootstrap.py --only library,indexes\n"
               "  python pipeline/bootstrap.py --only thumbs --force\n")
    ap.add_argument("--only", default="", metavar="A,B",
                    help="只跑这几步（逗号分隔；别名 indexes / sim / thumb / all）")
    ap.add_argument("--check", action="store_true", help="只体检，不下载")
    ap.add_argument("--with-expressions", action="store_true", help="全量素材额外下载或核验所有拆分表情")
    ap.add_argument("--text-only", action="store_true", help="只准备剧情正文和搜索，不下载演出或音色")
    ap.add_argument("--force", nargs="*", default=[], metavar="STEP",
                    help="强制重做（不带值 = 全部重做）")
    ap.add_argument("--workers", type=int, default=8,
                    help="并发上限（默认 8，抓取脚本各自还会再收紧）")
    ap.add_argument("--interval", default="0.12",
                    help="请求最小间隔秒数（默认 0.12，越大越温柔）")
    ap.add_argument("--retries", type=int, default=2,
                    help="网络类失败的重试次数（默认 2）")
    args = ap.parse_args(argv)

    all_steps = build_steps(args)
    names = [s.name for s in all_steps]
    if args.only:
        selected = resolve_only(args.only, names)
        if not selected:
            raise SystemExit("--only 没有选中任何步骤")
        steps = [s for s in all_steps if s.name in selected]
    else:
        steps = all_steps

    if args.force == [] and "--force" in (argv or sys.argv[1:]):
        args.force_steps = set(names)          # --force 不带值 = 全部重做
    else:
        args.force_steps = set()
        for v in args.force or []:
            for nm in re.split(r"[,，]", v):
                nm = nm.strip().lower()
                if not nm:
                    continue
                if nm in names:
                    args.force_steps.add(nm)
                elif nm in ALIASES and ALIASES[nm]:
                    args.force_steps.update(ALIASES[nm])
                else:
                    raise SystemExit(f"--force 不认识这一步: {nm}")

    if args.check:
        return cmd_check(steps, load_state())
    try:
        return Runner(args).run(steps)
    except KeyboardInterrupt:
        print("\n已中断。已完成的步骤记在 data/_bootstrap.json 里，重跑会接着来。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
