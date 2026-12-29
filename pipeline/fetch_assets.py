#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""演出资产镜像：把剧情脚本引用到的图片/音频从 PRTS CDN 拉到 ``data/assets/``。

数据源（已实测：无鉴权、无防盗链、CORS 全开）::

    背景   https://torappu.prts.wiki/assets/avg/background/<image>.png
    CG     https://torappu.prts.wiki/assets/avg/images/<image>.png
    立绘   https://torappu.prts.wiki/assets/avg/characters/<group>/<group>$N.png
    音效   https://torappu.prts.wiki/assets/audio/avg/<key>.mp3
    音乐   https://torappu.prts.wiki/assets/audio/music/<act>/<name>.mp3

    元数据 https://torappu.prts.wiki/assets/avg/character.json     (1872 组立绘 pos/size/array)
           https://torappu.prts.wiki/assets/avg/metadata.json      (backgroundPpuMap / imagePpuMap)

脚本来自官方 gamedata（与 PRTS 逐行相同），不抓 wiki::

    https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master
        /cn/gamedata/story/activities/<event>/<file>.txt

用法::

    python pipeline/fetch_assets.py --meta                  # 只拉两份元数据
    python pipeline/fetch_assets.py --event act53side       # 拉该活动全部章节所需资产
    python pipeline/fetch_assets.py --scene <sceneId>       # 按单章剧本补：只下本地缺的
    python pipeline/fetch_assets.py --scene <id1> --scene <id2>   # 可重复
    python pipeline/fetch_assets.py --all                   # 全量镜像（bg/img/audio/music）
    python pipeline/fetch_assets.py --all --with-characters # 加上全部立绘（很占盘）
    python pipeline/fetch_assets.py --all-chars --sample 20 # 抽样 20 组：体积/耗时推算
    python pipeline/fetch_assets.py --all-chars             # 全量立绘（分批 300 组，可续跑）
    python pipeline/fetch_assets.py --all-chars --with-expressions  # 同时补齐拆分表情
    python pipeline/fetch_assets.py --verify                # PIL 抽查已下载图片
    python pipeline/fetch_assets.py --event act53side --dry-run   # 只解析不下载

硬性约束（照抄自 PLAN/任务书，别改）：
  * 并发 <= 8；单文件失败重试，指数退避
  * 遇 429/503 立刻把并发降到 1，冷却 30s，之后每连续成功 20 个 +1 逐步恢复
  * 断点续传：本地文件存在且 size>0 就跳过
  * 每 50 个文件打印一行进度；stdout 不要管道给 tail（会缓冲看不出进度）

``--all-chars`` 的「别把 CDN 打挂」策略（13386 张立绘，必须慢慢来）：
  * 初始并发 4、恢复上限 6（不是 8），429/503 -> 并发 1 + 冷却 45s
  * **全局最小间隔 0.12s**：所有 worker 共享，相邻请求开始时刻至少隔 0.12s
    （≈8 req/s 封顶），突发并发打不出来
  * 单文件重试 4 次，退避 1.5 / 4 / 8 / 15s
  * **完整性校验**：PNG 必须 %PNG 魔数且 > 2 KB（`char_empty` 那张 24x24 空白底除外）；
    MP3 必须 >= 1 KB 且带 ID3/帧同步头；200 但内容不合格也算失败并重试，
    绝不把 57 字节占位当成功
  * 原子写 `.part` + `os.replace`；已存在但校验不过的坏文件会被删掉重下
  * 分批（默认 300 组/批），每批落 manifest + 报告，中断后重跑接着来

产物::

    data/assets/character.json     data/assets/metadata.json
    data/assets/background/*.png   data/assets/images/*.png
    data/assets/characters/<group>/<group>$N.png
    data/assets/audio/avg/*.mp3    data/assets/audio/music/<act>/*.mp3
    data/assets/scripts/<event>/*.txt     脚本缓存
    data/assets/_index/*.json             CDN 文件名索引缓存
    data/assets/manifest.json             每个资产的原 URL / 本地路径 / 字节数
    data/assets/missing.json              拉不到的东西 + 原因
    data/assets/missing_characters.json   立绘失败清单（上游真缺的单独标）
    data/assets/coverage_<event>.json     覆盖率报告
    data/assets/coverage_characters.json  --all-chars 分批报告 + 采样推算
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import quote

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terrastory import config, portrait_assets  # noqa: E402
from pipeline import fetch_story_text  # noqa: E402

# 控制台/日志统一 UTF-8（Windows 默认 cp936，中文进度会变成乱码）
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

CDN = "https://torappu.prts.wiki/assets"
MANIFEST_API = "https://torappu.prts.wiki/api/v1/manifest/{ver}/children"
SEARCH_API = "https://torappu.prts.wiki/api/v1/manifest/{ver}/search"
VERSION_API = "https://torappu.prts.wiki/api/v1/version"
GAMEDATA = config.GAMEDATA_RAW.rstrip("/")

ASSETS = config.DATA / "assets"
INDEX_DIR = ASSETS / "_index"
SCRIPTS_DIR = ASSETS / "scripts"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory/0.1 (+asset mirror)"

MAX_WORKERS = 8          # 硬上限，任务书要求并发 <= 8
RETRIES = 3              # 失败重试 3 次（共 4 次尝试）
BACKOFF = (1.0, 2.0, 4.0)
THROTTLE_COOL = 30.0     # 429/503 后冷却
THROTTLE_STEP = 20       # 连续成功多少个再 +1 并发
PROGRESS_EVERY = 50

# ---- 全量立绘镜像（--all-chars）的保守限流默认值 ----
# PRTS CDN 在突发并发下会返 57 字节的假 MP3 / 空图；立绘动辄 2 MB，硬冲只会被限流。
DEF_WORKERS = 4          # 初始并发
DEF_MAX_WORKERS = 6      # 恢复上限（不是 8）
DEF_MIN_INTERVAL = 0.12  # 全局最小请求间隔：所有 worker 共享，≈8 req/s 封顶
DEF_COOLDOWN = 45.0      # 429/503 后冷却 30-60s 之间取中
DEF_RECOVER_STEP = 50    # 连续成功 50 个才 +1 并发

CHAR_RETRIES = 4         # 单文件 4 次重试（共 5 次尝试）
CHAR_BACKOFF = (1.5, 4.0, 8.0, 15.0)

# ---- 完整性校验 ----
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_MIN_BYTES = 2048     # 立绘不可能小于 2 KB；57 字节占位会在这里被拦下
MP3_MIN_BYTES = 1024
# 引擎里确实存在的小图（24x24 空白底），不能按 2 KB 卡
PNG_TINY_STEMS = {"char_empty"}

# manifest 里 audio/sound_beta_2/X/Y -> assets/audio/X/Y.mp3
AUDIO_ROOT = "audio/sound_beta_2/"

# 需要遍历的音频目录（avg 是剧情音效，ambience/general 兜底）
AUDIO_DIRS = ("audio/sound_beta_2/avg", "audio/sound_beta_2/ambience",
              "audio/sound_beta_2/general")


def log(msg: str) -> None:
    print(msg, flush=True)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} GB"


def fmt_dur(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}min"
    return f"{seconds / 3600:.1f}h"


def free_gb(path: Path = ASSETS) -> float:
    """剩余磁盘空间（GB）。Windows 上没有 statvfs，直接用 shutil。"""
    try:
        import shutil
        return shutil.disk_usage(path).free / 1024 ** 3
    except OSError:
        return float("nan")


def atomic_write_bytes(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 独立暂存文件，防止多项下载并发时覆盖另一个写入者。
    fh = tempfile.NamedTemporaryFile(dir=dst.parent, prefix="ts-", suffix=".part", delete=False)
    tmp = Path(fh.name)
    try:
        with fh:
            fh.write(data)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_json(dst: Path, obj) -> None:
    atomic_write_bytes(
        dst,
        json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
    )


# --------------------------------------------------------------------------- #
# 完整性校验：坏文件宁可判定为「没下到」，也不要留在镜像里
# --------------------------------------------------------------------------- #

PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def asset_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".png":
        return "portrait" if path.parent.parent.name == "characters" else "png"
    if suffix == ".mp3":
        return "mp3"
    if suffix == ".json":
        return "json"
    return "text"


def content_problem(data: bytes, kind: str, stem: str = "") -> str | None:
    """返回问题描述；None 表示内容合格。"""
    if not data:
        return "empty-body"
    if kind == "portrait":
        # 脸片可能不到 2 KiB，使用完整 PNG 校验。
        return None if portrait_assets.valid_png_bytes(data) else "bad-portrait"
    if kind == "png":
        if not data.startswith(PNG_MAGIC):
            # 典型的错误页 / 空占位（有的 CDN 会回一段 HTML）
            head = data[:16]
            return f"not-png({head[:8]!r})"
        limit = 64 if stem in PNG_TINY_STEMS else PNG_MIN_BYTES
        if len(data) < limit:
            return f"png-too-small({len(data)}B)"
        if not data.endswith(PNG_END):
            return "png-truncated"
        return None
    if kind == "mp3":
        if len(data) < MP3_MIN_BYTES:
            return f"mp3-too-small({len(data)}B)"
        if not (data.startswith(b"ID3") or data[0] == 0xFF):
            return "mp3-bad-header"
        return None
    if kind == "json":
        try:
            json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return "bad-json"
        return None
    return None


def asset_valid(path: Path, kind: str | None = None) -> bool:
    """校验本地资产，立绘和小表情使用同一套 PNG 检查。"""
    try:
        size = path.stat().st_size
        if size <= 0:
            return False
        kind = kind or asset_kind(path)
        if kind == "portrait":
            return portrait_assets.valid_png(path)
        if kind == "png":
            limit = 64 if path.stem in PNG_TINY_STEMS else PNG_MIN_BYTES
            if size < limit:
                return False
        if kind == "mp3" and size < MP3_MIN_BYTES:
            return False
        with open(path, "rb") as fh:
            head = fh.read(16)
            if kind == "png":
                fh.seek(-len(PNG_END), 2)
                if fh.read() != PNG_END:
                    return False
    except OSError:
        return False
    if kind == "png":
        return head.startswith(PNG_MAGIC)
    if kind == "mp3":
        return head.startswith(b"ID3") or (len(head) > 0 and head[0] == 0xFF)
    if kind == "json":
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError, OSError):
            return False
    return True


# --------------------------------------------------------------------------- #
# 并发闸门：动态降并发 / 冷却
# --------------------------------------------------------------------------- #

class Gate:
    """动态并发闸门。

    普通情况下最多 ``limit`` 个请求同时在飞；一旦收到 429/503，把 limit 压到 1 并
    冷却 ``cool`` 秒，之后每连续成功 ``step`` 次恢复 +1，直到 ``max_limit``。
    """

    def __init__(self, start: int = DEF_WORKERS, max_limit: int = DEF_MAX_WORKERS,
                 step: int = DEF_RECOVER_STEP, cool: float = DEF_COOLDOWN) -> None:
        self.max_limit = max(1, min(max_limit, MAX_WORKERS))
        self.limit = max(1, min(start, self.max_limit))
        self.start = self.limit
        self.step = max(1, step)
        self.cool = max(0.0, cool)
        self.inflight = 0
        self.pause_until = 0.0
        self.ok_streak = 0
        self.throttles = 0
        self._cond = threading.Condition()

    def acquire(self) -> None:
        with self._cond:
            while True:
                now = time.monotonic()
                if now < self.pause_until:
                    self._cond.wait(min(self.pause_until - now, 0.5))
                    continue
                if self.inflight < self.limit:
                    self.inflight += 1
                    return
                self._cond.wait(0.2)

    def release(self, ok: bool) -> None:
        with self._cond:
            self.inflight -= 1
            if ok:
                self.ok_streak += 1
                if self.limit < self.max_limit and self.ok_streak >= self.step:
                    self.limit += 1
                    self.ok_streak = 0
            self._cond.notify_all()

    def throttle(self) -> None:
        with self._cond:
            self.throttles += 1
            self.limit = 1
            self.ok_streak = 0
            self.pause_until = max(self.pause_until, time.monotonic() + self.cool)
            self._cond.notify_all()


# --------------------------------------------------------------------------- #
# 统计 + 进度
# --------------------------------------------------------------------------- #

@dataclass
class Stats:
    total: int = 0
    done: int = 0
    ok: int = 0
    skip: int = 0
    missing: int = 0
    fail: int = 0
    corrupt: int = 0          # 200 但内容是占位/坏文件，判为没下到
    retries: int = 0
    nbytes: int = 0           # 处理过的字节（含 skip，进度用）
    ok_bytes: int = 0         # 真正新下到磁盘的字节（报告用）
    t0: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def tick(self, kind: str, nbytes: int = 0, extra: str = "") -> None:
        with self._lock:
            self.done += 1
            setattr(self, kind, getattr(self, kind) + 1)
            self.nbytes += nbytes
            if kind == "ok":
                self.ok_bytes += nbytes
            if self.done % PROGRESS_EVERY == 0 or self.done == self.total:
                elapsed = max(time.monotonic() - self.t0, 0.01)
                rate = self.nbytes / elapsed
                pct = 100.0 * self.done / max(self.total, 1)
                log(f"  [{self.done:5d}/{self.total:5d}] {pct:5.1f}%  "
                    f"{human(self.nbytes):>10s}  {human(rate)}/s  "
                    f"skip={self.skip} missing={self.missing} "
                    f"bad={self.corrupt} retry={self.retries}"
                    + (f"  {extra}" if extra else ""))

    def add_retry(self) -> None:
        with self._lock:
            self.retries += 1


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

class Http:
    """带「闸门 + 全局最小间隔」的 HTTP 客户端。

    两道保险叠加：
      * ``Gate`` 控制同时在飞的请求数（429/503 时降到 1 并冷却）
      * ``min_interval`` 全局节流：不管几个 worker，相邻两个请求的**开始时刻**
        至少间隔这么久（0.12s ≈ 8 req/s），突发并发打不出来
    """

    def __init__(self, workers: int = DEF_WORKERS,
                 max_workers: int = DEF_MAX_WORKERS,
                 min_interval: float = DEF_MIN_INTERVAL,
                 cooldown: float = DEF_COOLDOWN,
                 retries: int = CHAR_RETRIES,
                 backoff: Sequence[float] = CHAR_BACKOFF) -> None:
        self.sess = requests.Session()
        self.sess.headers.update({"User-Agent": UA})
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS * 2, max_retries=0
        )
        self.sess.mount("https://", adapter)
        self.sess.mount("http://", adapter)
        self.min_interval = max(0.0, min_interval)
        self.retries = max(0, retries)
        self.backoff = tuple(backoff) or (1.0,)
        self.gate = Gate(start=workers, max_limit=max_workers, cool=cooldown)
        self.stats = Stats()
        self._pace_lock = threading.Lock()
        self._next_slot = 0.0

    # -- 全局最小间隔 -------------------------------------------------------- #
    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            slot = self._next_slot if self._next_slot > now else now
            self._next_slot = slot + self.min_interval
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def _backoff(self, attempt: int) -> None:
        time.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])

    # -- 元数据/索引用的轻量 GET -------------------------------------------- #
    def get_json(self, url: str, timeout: int = 60, retries: int | None = None):
        attempts = self.retries if retries is None else retries
        for attempt in range(attempts + 1):
            released = False
            try:
                self._pace()
                self.gate.acquire()
                r = self.sess.get(url, timeout=(6, min(timeout, 30)))
                code = r.status_code
                if code == 200:
                    payload = r.json()          # 先解析再放闸：json 异常不会重复 release
                    self.gate.release(True)
                    released = True
                    return payload
                if code in (429, 503):
                    self.gate.release(False)
                    released = True
                    self.gate.throttle()
                    log(f"  !! {code} 限流，并发降到 1，冷却 {self.gate.cool:.0f}s")
                else:
                    self.gate.release(True)
                    released = True
                    if code == 404:
                        return None
            except Exception:  # noqa: BLE001 - 网络抖动统一重试
                if not released:
                    self.gate.release(False)
                    released = True
            if attempt < attempts:
                self._backoff(attempt)
        return None

    # -- 下载 --------------------------------------------------------------- #
    def fetch(self, urls: Sequence[str], dst: Path, timeout: int = 120,
              kind: str | None = None) -> tuple[str, int]:
        """按顺序试 urls，第一个「200 且内容合格」的写入 dst。

        返回 (status, bytes)：status ∈ ok / skip / missing / fail / corrupt。
        missing = 所有候选都 404（上游确实没有）；corrupt = 只有占位/坏文件；
        fail = 重试后仍然失败（网络/5xx）。

        只有取得并验证新文件后才原子替换旧文件。
        """
        kind = kind or asset_kind(dst)
        if dst.is_file() and asset_valid(dst, kind):
            return "skip", dst.stat().st_size

        saw_corrupt = False
        saw_failure = False
        attempts_total = self.retries + 1
        for url in urls:
            for attempt in range(attempts_total):
                released = False
                try:
                    self._pace()
                    self.gate.acquire()
                    r = self.sess.get(url, timeout=(6, min(timeout, 30)))
                    code = r.status_code
                    if code == 200:
                        data = r.content
                        problem = content_problem(data, kind, dst.stem)
                        if problem is None:
                            self.gate.release(True)
                            released = True
                            atomic_write_bytes(dst, data)
                            return "ok", len(data)
                        # 200 但内容是占位/错误页：当成暂时现象重试，不写入磁盘
                        self.gate.release(False)
                        released = True
                        saw_corrupt = True
                        last_err = "corrupt"
                        log(f"  !!! 内容不合格 {problem} {url}（第 {attempt + 1} 次）")
                    elif code == 404:
                        self.gate.release(True)
                        released = True
                        last_err = "404"
                        break  # 换下一个候选 URL，404 不重试
                    elif code in (429, 503):
                        self.gate.release(False)
                        released = True
                        self.gate.throttle()
                        log(f"  !! {code} 限流，并发降到 1，冷却 {self.gate.cool:.0f}s")
                        last_err = str(code)
                    else:
                        self.gate.release(True)
                        released = True
                        last_err = f"http{code}"
                except Exception as exc:  # noqa: BLE001
                    if not released:
                        self.gate.release(False)
                        released = True
                    last_err = f"{type(exc).__name__}"
                if attempt < self.retries:
                    self.stats.add_retry()
                    self._backoff(attempt)
            if last_err not in ("404", "corrupt"):
                saw_failure = True
        # 最后一个备选的 404 不能掩盖其他地址的超时或损坏。
        if not urls or saw_failure:
            return "fail", 0
        return ("corrupt" if saw_corrupt else "missing"), 0

    # -- manifest API ------------------------------------------------------- #
    def manifest_children(self, ver: int, path: str | None):
        url = MANIFEST_API.format(ver=ver)
        data = self.get_json(url if path is None else f"{url}?dir={path}", timeout=90)
        return data if isinstance(data, list) else None

    def manifest_search(self, ver: int, q: str):
        data = self.get_json(SEARCH_API.format(ver=ver) + f"?q={requests.utils.quote(q)}",
                             timeout=45)
        return data if isinstance(data, list) else []


# --------------------------------------------------------------------------- #
# 脚本解析
# --------------------------------------------------------------------------- #

_DIRECTIVE = re.compile(r"\[([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_ATTR = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*("(?:[^"\\]|\\.)*"|[^,)]*)')
# 立绘 token：和引擎 charLink() 的正则保持一致（见 Resolver._char_index）
_CHAR_TOKEN_RE = re.compile(r"^([^@#$]+)(?:([@#$])([a-z\d]+)|#(\d+)\$(\d+))?$", re.I)
# 立绘 token 的组名部分（'#' / '$' / '@' 之前）
_GROUP_OF_RE = re.compile(r"^([^@#$]+)")


def iter_directives(text: str):
    """产出 (指令名, 参数串, 起始下标)。参数串扫到配对的 ')'，引号内的括号不算。"""
    i, n = 0, len(text)
    while True:
        m = _DIRECTIVE.search(text, i)
        if not m:
            return
        j, depth, quote = m.end(), 1, None
        while j < n:
            ch = text[j]
            if quote:
                if ch == "\\":
                    j += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        yield m.group(1), text[m.end():j], m.start()
        i = j + 1


def parse_attrs(arg: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR.finditer(arg):
        val = m.group(2).strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        out[m.group(1)] = val
    return out


@dataclass
class Refs:
    """一个脚本文件里出现的全部资产引用（原始 token，未解析成 URL）。"""
    background: Counter = field(default_factory=Counter)
    image: Counter = field(default_factory=Counter)
    character: Counter = field(default_factory=Counter)
    sound: Counter = field(default_factory=Counter)
    music: Counter = field(default_factory=Counter)
    effect: Counter = field(default_factory=Counter)     # 引擎特效，CDN 无文件

    def merge(self, other: "Refs") -> None:
        for name in ("background", "image", "character", "sound", "music", "effect"):
            getattr(self, name).update(getattr(other, name))


_BG_DIRECTIVES = {"background", "backgroundtween", "largebgtween"}
_IMG_DIRECTIVES = {"image", "cgitem", "hidecgitem"}


def parse_script(text: str) -> Refs:
    refs = Refs()
    for name, arg, _pos in iter_directives(text):
        d = name.lower()
        a = parse_attrs(arg)

        # ---- 图片类 ---------------------------------------------------- #
        image = a.get("image")
        if image:
            if d in _BG_DIRECTIVES:
                refs.background[image] += 1
            elif d in _IMG_DIRECTIVES:
                refs.image[image] += 1
        if d == "gridbg" and a.get("imagegroup"):
            for piece in a["imagegroup"].split("/"):
                piece = piece.strip()
                if piece:
                    refs.background[piece] += 1

        # ---- 立绘 ------------------------------------------------------ #
        if d in ("charslot", "charactercutin") and a.get("name"):
            refs.character[a["name"].strip()] += 1
        elif d == "character":
            # 老式主线/活动： [Character(name="avg_npc_029", name2="char_325_bison_1#2")]
            for key in ("name", "name2"):
                v = (a.get(key) or "").strip()
                if v:
                    refs.character[v] += 1
        elif d == "interlude":
            for key in ("name", "char"):
                v = (a.get(key) or "").strip()
                if v.startswith("avg_"):
                    refs.character[v] += 1
                elif v.startswith("bg_"):
                    refs.background[v] += 1
        elif d == "avgdisplay":
            v = (a.get("name") or "").strip()
            if v.startswith("bg_"):
                refs.background[v] += 1
            elif v.startswith("avg_"):
                refs.character[v] += 1
            elif v.startswith("$"):
                refs.effect[v] += 1
            elif v:
                refs.image[v] += 1          # 例: avgdisplay(style="animekv")

        # ---- 音频 ------------------------------------------------------ #
        if d in ("playsound", "soundvolume", "stopsound"):
            v = (a.get("key") or "").strip()
            if v:
                refs.sound[v] += 1
        elif d in ("playmusic", "stopmusic"):
            for key in ("intro", "key"):
                v = (a.get(key) or "").strip()
                if v:
                    refs.music[v] += 1

        # ---- 引擎特效（记录但不下载） ---------------------------------- #
        if d in ("bgeffect", "effect"):
            v = (a.get("name") or "").strip()
            if v:
                refs.effect[v] += 1
        elif d == "animtext" and a.get("name"):
            refs.effect[a["name"].strip()] += 1

    return refs


# --------------------------------------------------------------------------- #
# 脚本抓取（官方 gamedata）
# --------------------------------------------------------------------------- #

def script_names_for(event: str) -> list[str]:
    """活动章节文件名的候选列表（不存在的会在抓取时静默跳过）。"""
    prefix = f"level_{event}_"
    names: list[str] = []
    for i in range(1, 21):
        for suffix in ("beg", "end"):
            names.append(f"{prefix}{i:02d}_{suffix}")
    for i in range(1, 13):
        names.append(f"{prefix}st{i:02d}")
    return names


def list_event_scripts(http: Http, event: str) -> list[str]:
    """列出活动目录下的 .txt。

    先用 GitHub contents API（1 次请求，结果缓存到 data/assets/scripts/<event>/_listing.json），
    拿不到就退回文件名模式扫描 —— 那样会多试十几二十个不存在的名字，静默跳过即可。
    """
    out_dir = SCRIPTS_DIR / event
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = out_dir / "_listing.json"
    if cache.is_file():
        try:
            names = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(names, list) and names:
                return [n for n in names if n.endswith(".txt")]
        except (json.JSONDecodeError, OSError):
            pass

    url = (f"https://api.github.com/repos/ArknightsAssets/ArknightsGamedata/"
           f"contents/cn/gamedata/story/activities/{event}")
    data = http.get_json(url, timeout=45)
    if isinstance(data, list) and data:
        names = sorted(
            x["name"] for x in data
            if x.get("type") == "file" and str(x.get("name", "")).endswith(".txt")
        )
        if names:
            atomic_write_json(cache, names)
            log(f"  脚本清单：GitHub 列出 {len(names)} 个 .txt")
            return names

    log("  脚本清单：GitHub API 不可用，退回文件名模式扫描（不存在的静默跳过）")
    return [f"{n}.txt" for n in script_names_for(event)]


def fetch_event_scripts(http: Http, event: str) -> tuple[dict[str, str], list[str]]:
    """下载该活动的全部章节脚本，返回 ({文件名: 文本}, 抓取失败的文件名列表)。

    上游没有的章节直接跳过，不报错（act53side 实测只存在 19 个：
    01_beg / 01_end / 02_beg / 03_end / 04_beg..09_end / st01..st03）。
    """
    out_dir = SCRIPTS_DIR / event
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{GAMEDATA}/cn/gamedata/story/activities/{event}/"

    scripts: dict[str, str] = {}
    failed: list[str] = []
    for fname in list_event_scripts(http, event):
        dst = out_dir / fname
        if dst.is_file() and dst.stat().st_size > 0:
            scripts[fname] = dst.read_text(encoding="utf-8", errors="replace")
            continue
        url = base + requests.utils.quote(fname)
        try:
            r = http.sess.get(url, timeout=45)
        except Exception:  # noqa: BLE001
            failed.append(fname)
            continue
        if r.status_code == 200 and r.content.strip():
            # gamedata 是 UTF-8；别用 r.text（无 charset 头会按 latin-1 解码成乱码）
            text = r.content.decode("utf-8-sig", errors="replace")
            atomic_write_bytes(dst, text.encode("utf-8"))
            scripts[fname] = text
        elif r.status_code != 404:
            failed.append(f"{fname}(http{r.status_code})")
    log(f"  脚本：{len(scripts)} 章已就绪" + (f"，抓取失败 {failed}" if failed else ""))
    return scripts, failed


# --------------------------------------------------------------------------- #
# 元数据
# --------------------------------------------------------------------------- #

def valid_meta(label: str, data) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    if label == "character.json":
        return all(isinstance(item, dict) for item in data.values()) and any(
            isinstance(item.get("array"), list) and item["array"] for item in data.values())
    return any(isinstance(item, (dict, list)) for item in data.values())


def fetch_meta(http: Http) -> tuple[dict, dict]:
    """拉 character.json / metadata.json，返回解析后的两个 dict。"""
    ASSETS.mkdir(parents=True, exist_ok=True)
    out = {}
    for remote, local, label in (
        ("avg/character.json", ASSETS / "character.json", "character.json"),
        ("avg/metadata.json", ASSETS / "metadata.json", "metadata.json"),
    ):
        dst: Path = local
        if dst.is_file() and dst.stat().st_size > 0:
            try:
                out[label] = json.loads(dst.read_text(encoding="utf-8-sig"))
                if not valid_meta(label, out[label]):
                    raise ValueError("素材清单结构无效")
                log(f"  元数据 {label}: 已存在 {human(dst.stat().st_size)}，"
                    f"{len(out[label])} 项")
                continue
            except (OSError, ValueError, RecursionError):
                log(f"  元数据 {label} 解析失败，重新下载")
        url = f"{CDN}/{remote}"
        deadline = time.monotonic() + 50
        log(f"[phase] 正在获取演出资源表 {label}")
        while True:
            data = http.get_json(url, timeout=20, retries=0)
            if valid_meta(label, data):
                atomic_write_bytes(dst, json.dumps(data, ensure_ascii=False).encode("utf-8"))
                out[label] = data
                log(f"  元数据 {label}: 下载 {human(dst.stat().st_size)}，{len(data)} 项")
                break
            if time.monotonic() > deadline:
                log("[user-error] PRTS 演出资源表连接失败或内容不完整。正文仍可阅读，稍后重试本章演出即可。")
                raise SystemExit(f"元数据 {label} 拉取失败：{url}")
            time.sleep(3)
    return out["character.json"], out["metadata.json"]


# --------------------------------------------------------------------------- #
# CDN 索引（音频 / 音乐文件名 -> 真实路径）
# --------------------------------------------------------------------------- #

class Indexes:
    """声音与音乐的文件名索引。

    manifest 里 ``audio/sound_beta_2/<sub>/<name>`` 对应
    ``assets/audio/<sub>/<name>.mp3``；音乐文件名常带 ``m_avg_`` 前缀且全小写，
    所以索引统一用「小写 basename」做 key。
    """

    def __init__(self, http: Http) -> None:
        self.http = http
        self.ver: int = 0
        self.sound: dict[str, str] = {}      # basename.lower() -> manifest path
        self.music: dict[str, str] = {}      # basename.lower() -> manifest path
        self.music_dirs: list[str] = []

    # -- 版本 ------------------------------------------------------------- #
    def load_version(self) -> int:
        data = self.http.get_json(VERSION_API, timeout=60)
        if isinstance(data, list) and data:
            self.ver = int(data[-1]["id"])
        else:
            self.ver = 368          # 兜底：实测可用的版本号
        return self.ver

    # -- 磁盘缓存 --------------------------------------------------------- #
    def load(self) -> bool:
        f = INDEX_DIR / "cdn_index.json"
        if not f.is_file():
            return False
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return False
        self.sound = obj.get("sound") or {}
        self.music = obj.get("music") or {}
        self.music_dirs = obj.get("music_dirs") or []
        self.ver = int(obj.get("version") or 0)
        return bool(self.sound or self.music)

    def save(self) -> None:
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_json(INDEX_DIR / "cdn_index.json", {
            "version": self.ver,
            "sound_count": len(self.sound),
            "music_count": len(self.music),
            "sound": self.sound,
            "music": self.music,
            "music_dirs": self.music_dirs,
        })

    # -- 构建 ------------------------------------------------------------- #
    def build(self) -> None:
        if not self.ver:
            self.load_version()
        log(f"  索引：manifest 版本 {self.ver}")

        for d in AUDIO_DIRS:
            kids = self.http.manifest_children(self.ver, d)
            if not kids:
                continue
            for k in kids:
                if k.get("nodeType") == "file":
                    self.sound.setdefault(k["name"].lower(), k["path"])
        log(f"  索引：音效 {len(self.sound)} 个")

        root = AUDIO_ROOT + "music"
        frontier = [root]
        seen_dirs: set[str] = set()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            while frontier:
                todo = [d for d in frontier if d not in seen_dirs][:400]
                for d in todo:
                    seen_dirs.add(d)
                results = list(pool.map(self._children, todo))
                frontier = []
                for d, kids in zip(todo, results):
                    if not kids:
                        continue
                    for k in kids:
                        if k.get("nodeType") == "file":
                            self.music.setdefault(k["name"].lower(), k["path"])
                        elif k.get("nodeType") == "directory":
                            frontier.append(k["path"])
        self.music_dirs = sorted(seen_dirs)
        log(f"  索引：音乐 {len(self.music)} 个（{len(self.music_dirs)} 个目录）")
        self.save()

    def _children(self, path: str):
        return self.http.manifest_children(self.ver, path) or []

    # -- 解析 ------------------------------------------------------------- #
    def resolve_music(self, key: str) -> str | None:
        """$wasteland_loop -> audio/sound_beta_2/music/<act>/m_avg_wasteland_loop"""
        k = key.lstrip("$").lower()
        for cand in (f"m_avg_{k}", k, f"m_{k}"):
            if cand in self.music:
                return self.music[cand]
        hits = [p for n, p in self.music.items() if n.endswith(k)]
        if len(hits) == 1:
            return hits[0]
        # 最后兜底：manifest 搜索（名字前缀不一定是 m_avg_）
        for item in self.http.manifest_search(self.ver, key.lstrip("$")):
            path = item.get("path", "")
            if path.startswith(AUDIO_ROOT + "music/") and item.get("nodeType") == "file":
                self.music[item["name"].lower()] = path
                return path
        return None

    def resolve_sound(self, key: str) -> str | None:
        """$d_avg_xxx / $clink -> audio/sound_beta_2/avg/<real-name>

        音效有 ``-001`` / ``-002`` 多 take 后缀（如 ``d_avg_flipphone_open-001``），
        所以名字完全对不上时再试一次 ``<name>-001``。
        """
        k = key.lstrip("$").lower()
        for cand in (k, f"d_avg_{k}", f"d_amb_{k}", f"d_{k}", f"{k}-001",
                     f"d_avg_{k}-001", f"d_amb_{k}-001"):
            if cand in self.sound:
                return self.sound[cand]
        hits = [p for n, p in self.sound.items() if n.endswith(k)]
        if len(hits) == 1:
            return hits[0]
        for item in self.http.manifest_search(self.ver, key.lstrip("$")):
            path = item.get("path", "")
            if path.startswith(AUDIO_ROOT) and item.get("nodeType") == "file" \
                    and "/music/" not in path:
                self.sound[item["name"].lower()] = path
                return path
        return None

    # -- 猜不到时给的“最接近候选”，方便上层做降级 -------------------------- #
    @staticmethod
    def _hints(index: dict[str, str], needle: str, limit: int = 3) -> list[str]:
        """猜不到时给「最接近的候选」：按名字里的英文片段加权匹配，供上层降级参考。"""
        needle = needle.lower().lstrip("$")
        chunks = [c for c in re.split(r"[^a-z]+", needle) if len(c) >= 5]
        if not chunks:
            chunks = [c for c in re.split(r"[^a-z]+", needle) if len(c) >= 4]
        scored: list[tuple[int, int, str]] = []
        for name, path in index.items():
            score = sum(len(c) for c in chunks if c in name)
            if needle in name:
                score += 100
            if score:
                scored.append((-score, len(name), path))
        return [p for _s, _n, p in sorted(scored)[:limit]]

    def hint_sound(self, k: str) -> list[str]:
        return self._hints(self.sound, k)

    def hint_music(self, k: str) -> list[str]:
        return self._hints(self.music, k)


def path_to_asset_url(manifest_path: str) -> str:
    """manifest 路径 -> CDN URL（按扩展名补后缀）。"""
    p = manifest_path
    if p.startswith(AUDIO_ROOT):
        return f"{CDN}/audio/{quote(p[len(AUDIO_ROOT):], safe='/')}.mp3"
    if p.startswith("avg/backgrounds/"):
        return f"{CDN}/avg/background/{p[len('avg/backgrounds/'):]}.png"
    if p.startswith("avg/images/"):
        return f"{CDN}/avg/images/{p[len('avg/images/'):]}.png"
    raise ValueError(f"未知 manifest 路径: {p}")


# --------------------------------------------------------------------------- #
# 立绘文件清单：character.json -> 真实 PNG 路径
# --------------------------------------------------------------------------- #

def item_image(meta: dict, item: dict) -> str | None:
    """立绘项 -> CDN 相对路径（不带 .png），和 build_sim_data.item_image() 同规则。"""
    img = str(item.get("image") or "").strip()
    if img:
        return img
    groups = meta.get("groups") or []
    gi = item.get("group")
    if isinstance(gi, int) and 0 <= gi < len(groups):
        base = str(groups[gi].get("base") or "").strip()
        if base:
            return base
    face = str(item.get("face") or "").strip()
    if face:
        g = face.split("/", 1)[0]
        return f"{g}/{g}$1"
    return None


def character_files(characters: dict) -> list[tuple[str, str]]:
    """character.json -> 去重后的 [(group, image_path)]，image_path 就是磁盘上那张 PNG。

    ``array`` 里的每个条目是「表情/差分」，很多条目共用同一张底图（``$N`` 身体变体），
    所以真实文件数远小于条目数（实测 13453 条 -> 3440 张）。
    """
    owner: dict[str, str] = {}
    for gname, meta in sorted(characters.items()):
        if not isinstance(meta, dict):
            continue
        for item in meta.get("array") or []:
            img = item_image(meta, item)
            if img:
                owner.setdefault(img, gname)
        for grp in meta.get("groups") or []:
            base = str(grp.get("base") or "").strip()
            if base:
                owner.setdefault(base, gname)
    return [(owner[p], p) for p in sorted(owner)
            if portrait_assets.valid_path(f"characters/{p}.png")]


def encode_image_path(image: str) -> str:
    """URL 路径编码：``#`` 是 fragment 分隔符，必须写成 %23（实测不编码会 404）。"""
    return image.replace("%", "%25").replace("#", "%23").replace(" ", "%20")


def char_need(image: str, *, expression: bool = False) -> Need:
    """立绘文件 -> Need。本地名沿用 ``characters/<image>.png``，保留原目录层级。"""
    urls = [f"{CDN}/avg/characters/{encode_image_path(image)}.png"]
    if image.lower() != image:
        urls.append(f"{CDN}/avg/characters/{encode_image_path(image.lower())}.png")
    return Need("expression" if expression else "character", image, urls, f"characters/{image}.png")


# --------------------------------------------------------------------------- #
# 需求解析：脚本 token -> 下载任务
# --------------------------------------------------------------------------- #

@dataclass
class Need:
    cat: str                       # background / image / character / expression / audio / music
    key: str                       # 脚本里的原始 token
    urls: list[str]                # 候选 URL（按顺序试）
    local: str                     # 相对 data/assets 的本地路径
    refs: int = 1
    note: str = ""


PORTRAITS = ("character", "expression")


def need_file(need: Need) -> Path | None:
    """返回真正可读取的文件，本地缓存为只读来源，不重复存进剧情库。"""
    if need.cat in PORTRAITS:
        return portrait_assets.find_portrait(need.local, assets=ASSETS)
    path = ASSETS / need.local
    return path if asset_valid(path) else None


def _available(needs: Iterable[Need]) -> dict[str, Path]:
    """单次下载的有效文件快照。清单和多种报告复用，避免全量重复扫盘。"""
    return {n.local: path for n in needs if (path := need_file(n))}


def _portrait_target_ok(path: str) -> bool:
    if not portrait_assets.valid_path(path):
        return False
    # data 自身可以是工作区联接，素材目录以下不允许再经过链接。
    dst = ASSETS / path
    return all(not (p.is_symlink() or p.is_junction()) for p in
               (ASSETS, dst.parent.parent, dst.parent, dst, dst.with_name(dst.name + ".part")))


# 变量表里还有数值、颜色和其他路径。只接受音频目录下无扩展名的相对文件名。
# 真实路径包含 act24side#retro 和 d_avg_walk_Kal'tsit_loop，拼 URL 时再转义。
_AUDIO_PATH = re.compile(r"audio/sound_beta_2/(?:[a-z0-9_-]+(?:#retro)?/)+[a-z0-9_-]+(?:'[a-z0-9_-]+)*")
_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[1-9]")


def _audio_path(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.isascii():
        return None
    path = value.lower()
    if not _AUDIO_PATH.fullmatch(path) or any(_DEVICE.fullmatch(p) for p in path.split("/")):
        return None
    return path


def story_audio_paths(variables: dict | None) -> dict[str, str]:
    """按播放器的规则将变量名和路径转小写。保留完整目录，不按文件名猜角色或音效。"""
    paths = {}
    if isinstance(variables, dict):
        for name, value in variables.items():
            if isinstance(name, str) and name and isinstance(value, str):
                path = _audio_path("audio/" + value)
                if path:
                    paths[name.lower()] = path
    return paths


def _story_variables(*, fetch_missing: bool = False) -> dict:
    target = config.DATA / "story" / "story_variables.json"
    variables = fetch_story_text.load_variables(target)
    if fetch_missing and not variables:
        if fetch_story_text.fetch_variables(2, target=target):
            variables = fetch_story_text.load_variables(target)
        if not variables:
            log("  [提示] 未取到剧本音频变量表，暂用 CDN 索引，部分音效可能缺失。")
    return variables


def _audio_need(cat: str, key: str, path: str) -> Need:
    local = "audio/" + path[len(AUDIO_ROOT):] + ".mp3"
    return Need(cat, key, [path_to_asset_url(path)], local)


class Resolver:
    def __init__(self, characters: dict, indexes: Indexes, variables: dict | None = None) -> None:
        self.audio_paths = story_audio_paths(variables)
        self.chars = characters
        # character.json 的键大小写不一致（AVG_char_501_Durin_1 / avg_npc_029），
        # 脚本 token 一律按小写查
        self.chars_low = {str(k).lower(): v for k, v in (characters or {}).items()}
        self.idx = indexes
        self.unresolved: list[dict] = []
        self._memo: dict[tuple[str, str], Need] = {}

    # -- 背景 ------------------------------------------------------------- #
    def background(self, name: str) -> Need:
        hit = self._memo.get(("background", name))
        if hit:
            return hit
        urls = [f"{CDN}/avg/background/{name.lower()}.png"]
        if name.lower() != name:
            urls.append(f"{CDN}/avg/background/{name}.png")
        need = Need("background", name, urls, f"background/{name}.png")
        self._memo[("background", name)] = need
        return need

    # -- CG / 图片 -------------------------------------------------------- #
    def image(self, name: str) -> Need:
        hit = self._memo.get(("image", name))
        if hit:
            return hit
        urls = [f"{CDN}/avg/images/{name}.png"]
        if name.lower() != name:
            urls.append(f"{CDN}/avg/images/{name.lower()}.png")
        need = Need("image", name, urls, f"images/{name}.png")
        self._memo[("image", name)] = need
        return need

    # -- 立绘 ------------------------------------------------------------- #
    @staticmethod
    def _char_index(meta: dict, token: str) -> int:
        """复刻引擎 charLink() 的下标算法，token -> array 下标。

        引擎正则： ``^([^@#$]+)(?:([@#$])([a-z\\d]+)|#(\\d+)\\$(\\d+))?$``
          * ``avg_x``        -> 0
          * ``avg_x#2``      -> 1（1 基，取第 2 个变体）
          * ``avg_x#2$1``    -> 在 ``$1`` 组里取第 2 个
          * ``avg_x$1``      -> 该 ``$1`` 组的第一张
        实际图上 ``$N`` 是身体变体、``#N`` 是表情/差分，都落成同一组内下标。
        """
        arr = meta.get("array") or []
        if not arr:
            return 0
        m = _CHAR_TOKEN_RE.match(token.strip())
        if not m:
            return 0
        sym, sym_arg, idx_pre, grp = m.group(2), m.group(3), m.group(4), m.group(5)
        if sym == "@":
            return next((k for k, entry in enumerate(arr)
                         if str(entry.get("alias") or "").casefold() == sym_arg.casefold()), 0)
        if any(arg and (not arg.isdecimal() or len(arg) > 8) for arg in (sym_arg, idx_pre, grp)):
            return 0
        names = [str(x.get("name") or "").lower() for x in arr]
        if sym == "$" or (idx_pre and grp):
            g = "$" + str(grp or sym_arg)
            i = int(idx_pre or sym_arg)
            ps = next((k for k, v in enumerate(names) if v.endswith(g)), -1)
            if ps < 0:
                return 0
            pe = next((k for k in range(ps + 1, len(names)) if not names[k].endswith(g)),
                      len(names)) - 1
            if sym:                       # 带 $ 的直接返回该组起点
                return ps
            i -= 1                        # '#N' 是 1 基
            if i > pe - ps or i < 0:      # 引擎这句会落到 ps，这里归一到组首
                i = 0
            return i + ps
        if sym == "#":
            i = int(sym_arg) - 1
            return 0 if i >= len(arr) or i < 0 else i
        return 0

    @staticmethod
    def _item_image(meta: dict, item: dict) -> str | None:
        """立绘项 -> CDN 相对路径（不带 .png），规则见模块级 ``item_image()``。"""
        return item_image(meta, item)

    def character(self, token: str) -> Need | None:
        """解析立绘 token 到 CDN 上的 PNG（``Character`` / ``charslot`` 通用）。

        URL 直接由 ``character.json`` 的 image/base 推出：

        * 平铺式 ``AVG_char_501_Durin_1/AVG_char_501_Durin_1``
        * 变体式 ``avg_npc_1718_1/avg_npc_1718_1$1``（同一身体的差分共用一个底图）

        两套命名并存：``$N`` 是身体变体，``#N`` 是表情/差分；解析不到就按组名
        猜 ``<group>/<group>.png`` 与 ``<group>/<group>$1.png`` 兜底。
        """
        hit = self._memo.get(("character", token))
        if hit:
            return hit
        group = _GROUP_OF_RE.match(token.strip())
        group = group.group(1) if group else token.strip()
        group = group.lower()
        meta = self.chars_low.get(group) or {}
        image = None
        if meta:
            arr = meta.get("array") or []
            idx = min(self._char_index(meta, token), max(0, len(arr) - 1))
            if arr:
                item = arr[idx]
                image = self._item_image(meta, item)
                face = portrait_assets.expression_path(meta, item)
                if face and portrait_assets.valid_path(face) and face.split("/")[1].lower() == group:
                    self._memo[("expression", token)] = char_need(
                        face.removeprefix("characters/").removesuffix(".png"), expression=True)
        if image and portrait_assets.valid_path(f"characters/{image}.png"):
            need = char_need(image)
            need.key = token
            self._memo[("character", token)] = need
            return need
        note = "character.json 里没有这个组（按组名猜路径）"
        local = f"characters/{group}/{group}.png"
        if not portrait_assets.valid_path(local):
            return None
        urls = [f"{CDN}/avg/characters/{group}/{group}.png",
                f"{CDN}/avg/characters/{group}/{group}$1.png"]
        need = Need("character", token, urls, local, note=note)
        self._memo[("character", token)] = need
        return need

    def expression(self, token: str) -> Need | None:
        """与底图使用相同的 array 下标。整图式表情已在 character() 中处理。"""
        self.character(token)
        return self._memo.get(("expression", token))

    def audio_path(self, key: str) -> str | None:
        return self.audio_paths.get(key[1:].lower()) if key.startswith("$") else None

    def ensure_audio_index(self, refs: Refs) -> None:
        """单章和活动只在变量表不能覆盖时查询索引。"""
        if self.idx.ver or all(self.audio_path(k) for k in (*refs.sound, *refs.music)):
            return
        if not self.idx.load():
            self.idx.build()
        elif not self.idx.ver:
            self.idx.load_version()

    # -- 音效 ------------------------------------------------------------- #
    def sound(self, key: str) -> Need | None:
        hit = self._memo.get(("audio", key))
        if hit:
            return hit
        path = self.audio_path(key) or _audio_path(self.idx.resolve_sound(key))
        if path:
            need = _audio_need("audio", key, path)
            self._memo[("audio", key)] = need
            return need

        # 索引/搜索都没命中：按约定猜 URL 再试一把（CDN 可能比 manifest 新）
        k = key.lstrip("$")
        guesses = [f"{CDN}/audio/avg/{c}.mp3"
                   for c in (k, f"{k}-001", f"d_avg_{k}", f"d_amb_{k}")]
        hint = self.idx.hint_sound(k)
        self.unresolved.append({
            "cat": "audio", "key": key, "url": guesses[0],
            "reason": "CDN 索引与 manifest 搜索都没有这个音效名",
            "hint": hint,
        })
        need = Need("audio", key, guesses, f"audio/avg/{k}.mp3",
                    note="CDN 未收录（索引+搜索均无）")
        self._memo[("audio", key)] = need
        return need

    # -- 音乐 ------------------------------------------------------------- #
    def music(self, key: str) -> Need | None:
        hit = self._memo.get(("music", key))
        if hit:
            return hit
        path = self.audio_path(key) or _audio_path(self.idx.resolve_music(key))
        if path:
            need = _audio_need("music", key, path)
            self._memo[("music", key)] = need
            return need

        k = key.lstrip("$").lower()
        guesses = [f"{CDN}/audio/music/avg/{c}.mp3"
                   for c in (f"m_avg_{k}", k, f"m_{k}")]
        hint = self.idx.hint_music(k)
        self.unresolved.append({
            "cat": "music", "key": key, "url": guesses[0],
            "reason": "CDN 音乐索引（997 首）与 manifest 搜索都没有这个曲名",
            "hint": hint,
        })
        need = Need("music", key, guesses, f"audio/music/avg/m_avg_{k}.mp3",
                    note="CDN 未收录（索引+搜索均无）")
        self._memo[("music", key)] = need
        return need


def build_needs(refs: Refs, resolver: Resolver) -> list[Need]:
    """把 N 个脚本的 Refs 合并成去重后的下载任务列表。"""
    needs: dict[str, Need] = {}

    def add(need: Need | None, count: int) -> None:
        if not need:
            return
        cur = needs.get(need.local)
        if cur:
            cur.refs += count
        else:
            # 解析器缓存会跨章节复用，统计次数限定在当前下载计划内。
            needs[need.local] = replace(need, refs=count)

    for name, cnt in refs.background.items():
        add(resolver.background(name), cnt)
    for name, cnt in refs.image.items():
        add(resolver.image(name), cnt)
    for token, cnt in refs.character.items():
        add(resolver.character(token), cnt)
        add(resolver.expression(token), cnt)
    for key, cnt in refs.sound.items():
        add(resolver.sound(key), cnt)
    for key, cnt in refs.music.items():
        add(resolver.music(key), cnt)
    return sorted(needs.values(), key=lambda n: (n.cat, n.local))


# --------------------------------------------------------------------------- #
# 下载执行
# --------------------------------------------------------------------------- #

def run_downloads(http: Http, needs: list[Need], limit: int = 0, *,
                  available: dict[str, Path] | None = None) -> dict[str, Need]:
    todo = needs[:limit] if limit else needs
    http.stats.total = len(todo)
    by_cat = Counter(n.cat for n in todo)
    log(f"\n共 {len(todo)} 个文件待处理：" +
        "  ".join(f"{k}={v}" for k, v in sorted(by_cat.items())))

    done_needs: dict[str, Need] = {}
    lock = threading.Lock()

    def work(need: Need) -> None:
        dst = ASSETS / Path(need.local)
        if need.cat in PORTRAITS:
            cached = need_file(need) if available is None else available.get(need.local)
            if cached:
                status, nbytes = "skip", cached.stat().st_size
            elif not _portrait_target_ok(need.local):
                status, nbytes = "fail", 0
                need.note = "立绘或表情目录包含链接或路径无效"
            else:
                status, nbytes = http.fetch(need.urls, dst, kind="portrait")
        else:
            status, nbytes = http.fetch(need.urls, dst)
        if status not in ("ok", "skip") and not need.note:
            need.note = {"missing": "404（所有候选 URL 上游都没有）",
                         "corrupt": "内容不合格（占位/错误页），重试后仍未拿到真图",
                         "fail": f"下载失败（重试 {http.retries} 次后仍失败）"}.get(status, status)
        with lock:
            done_needs[need.local] = need
        http.stats.tick(status, nbytes)

    # 线程数跟闸门上限走：真正的并发由 Gate 控制，这里不用开满 8
    with ThreadPoolExecutor(max_workers=max(1, http.gate.max_limit)) as pool:
        list(pool.map(work, todo))
    return done_needs


# --------------------------------------------------------------------------- #
# manifest / missing / coverage
# --------------------------------------------------------------------------- #

def load_manifest() -> dict:
    f = ASSETS / "manifest.json"
    if f.is_file():
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(obj.get("assets"), dict):
                return obj
        except (json.JSONDecodeError, OSError):
            pass
    return {"cdn": CDN, "assets": {}}


def record_manifest(manifest: dict, needs: Iterable[Need],
                    available: dict[str, Path] | None = None) -> None:
    assets = manifest.setdefault("assets", {})
    for need in needs:
        dst = need_file(need) if available is None else available.get(need.local)
        if not dst:
            assets.pop(need.local, None)
            continue
        assets[need.local] = {
            "url": need.urls[0],
            "path": need.local,
            "bytes": dst.stat().st_size,
            "cat": need.cat,
            **({"cached": True} if dst != ASSETS / need.local else {}),
            "key": need.key,
            "refs": need.refs,
        }


def save_manifest(manifest: dict) -> None:
    assets = manifest.get("assets") or {}
    manifest["count"] = len(assets)
    manifest["total_bytes"] = sum(v.get("bytes", 0) for v in assets.values())
    manifest["generated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    atomic_write_json(ASSETS / "manifest.json", manifest)
    log(f"  manifest.json: {manifest['count']} 项 / {human(manifest['total_bytes'])}")


def write_missing(event: str | None, needs: list[Need],
                  unresolved: list[dict], effect_refs: Counter,
                  scripts_missing: list[str]) -> dict:
    # unresolved 只提供 reason/hint 细节，条目本身已经在 needs 里（避免重复计数）
    extra = {(u["cat"], u["key"]): u for u in unresolved}
    missing: list[dict] = []
    missing_keys: set[tuple[str, str]] = set()
    for need in needs:
        if need_file(need):
            continue
        info = extra.get((need.cat, need.key)) or {}
        entry = {
            "cat": need.cat,
            "key": need.key,
            "url": need.urls[0],
            "local": need.local,
            "reason": need.note or info.get("reason") or "not-downloaded",
            "refs": need.refs,
        }
        if info.get("hint"):
            entry["hint_nearest"] = info["hint"]
        missing.append(entry)
        missing_keys.add((need.cat, need.key))
    for key, info in extra.items():
        if key not in missing_keys:            # 理论上不会走到
            missing.append(info)

    skipped = [
        {"cat": "effect", "key": k, "refs": v,
         "reason": "引擎特效（$eb_/$e_ 粒子/表情），CDN 无独立文件，属渲染层资源"}
        for k, v in sorted(effect_refs.items())
    ]

    report = {
        "event": event,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "missing_count": len(missing),
        "skipped_count": len(skipped),
        "missing": missing,
        "skipped_not_downloadable": skipped,
        "scripts_not_found": scripts_missing,
    }
    atomic_write_json(ASSETS / "missing.json", report)
    return report


def per_category(needs: list[Need], available: dict[str, Path] | None = None) -> dict[str, dict]:
    """按真实文件汇总。downloaded 表示本机可用数量，包含已存在的本地缓存。"""
    per = {}
    for need in needs:
        row = per.setdefault(need.cat, dict(required=0, downloaded=0, missing=0, bytes=0))
        row["required"] += 1
        dst = need_file(need) if available is None else available.get(need.local)
        if dst:
            row["downloaded"] += 1
            row["bytes"] += dst.stat().st_size
        else:
            row["missing"] += 1
    return per


def portrait_stats(needs: Iterable[Need], *, assets: Path | None = None) -> dict[str, dict]:
    """体检入口与命令行使用同一计数口径。传入已按相对路径去重的下载计划。"""
    root = ASSETS if assets is None else assets
    result = {cat: dict(required=0, available=0, missing=0) for cat in PORTRAITS}
    for need in needs:
        if need.cat in result:
            row = result[need.cat]
            row["required"] += 1
            found = portrait_assets.find_portrait(need.local, assets=root)
            row["available" if found else "missing"] += 1
    return result


def _portrait_report(needs: list[Need], available: dict[str, Path]) -> dict:
    portraits = {cat: [n.local for n in needs if n.cat == cat] for cat in PORTRAITS}
    return {"portraits": portraits, "per_category": per_category(needs, available)}


def write_coverage(event: str, needs: list[Need],
                   refs_total: int, effect_refs: Counter,
                   per_chapter: dict[str, dict] | None = None) -> dict:
    per = per_category(needs)
    total = {"required": sum(r["required"] for r in per.values()),
             "downloaded": sum(r["downloaded"] for r in per.values()),
             "missing": sum(r["missing"] for r in per.values()),
             "bytes": sum(r["bytes"] for r in per.values())}
    report = {
        "event": event,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "script_refs_total": refs_total,
        "engine_effects_not_downloadable": len(effect_refs),
        "per_category": {k: v for k, v in sorted(per.items())},
        "per_chapter": per_chapter or {},
        "total": total,
    }
    atomic_write_json(ASSETS / f"coverage_{event}.json", report)
    return report


def chapter_coverage(scripts: dict[str, str], resolver: Resolver) -> dict[str, dict]:
    """逐章统计（同一资产在章内去重）。依赖 Resolver 的 memo，所以不额外发请求。"""
    out: dict[str, dict] = {}
    for fname, text in sorted(scripts.items()):
        ch_needs = build_needs(parse_script(text), resolver)
        row = {"required": len(ch_needs), "downloaded": 0, "missing": 0, "missing_keys": []}
        available = _available(ch_needs)
        row.update(_portrait_report(ch_needs, available))
        for need in ch_needs:
            if need.local in available:
                row["downloaded"] += 1
            else:
                row["missing"] += 1
                row["missing_keys"].append(f"{need.cat}:{need.key}")
        out[fname] = row
    return out


# --------------------------------------------------------------------------- #
# --scene：按章节补资产（只下本地缺的）
# --------------------------------------------------------------------------- #

def scene_asset(scene_id: str) -> str | None:
    """sceneId -> 剧本 asset。

    和演出宿主页取法一致：``data/library/scene/<id>.json`` 里第一条带
    ``lines[].source.asset`` 的记录。
    """
    p = config.DATA / "library" / "scene" / f"{scene_id}.json"
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    for line in obj.get("lines") or []:
        src = line.get("source") or {}
        asset = src.get("asset")
        if asset:
            return str(asset)
    return None


def scene_story(scene_id: str) -> tuple[str | None, str | None]:
    """sceneId -> (asset, 剧本原文)；剧本已由 fetch_story 镜像在 data/story/。"""
    asset = scene_asset(scene_id)
    if not asset:
        return None, None
    p = config.DATA / "story" / f"{asset}.txt"
    if not p.is_file():
        return asset, None
    return asset, p.read_text(encoding="utf-8", errors="replace")


def run_scenes(http: Http, characters: dict, args, manifest: dict) -> list[dict]:
    """``--scene <sceneId>``：扫描该章剧本引用到的立绘/背景/图片/音效/音乐，
    只下载本地缺失的那些。返回逐章报告。"""
    idx = Indexes(http)
    resolver = Resolver(characters, idx, _story_variables())
    if args.refresh_index:
        idx.build()
    manifest["cdn"] = CDN
    manifest.setdefault("assets", {})
    rows: list[dict] = []

    for sid in args.scene:
        asset, text = scene_story(sid)
        log(f"\n---- 章节 {sid} ----")
        if not asset:
            log(f"  [跳过] data/library/scene/{sid}.json 不存在或没有 source.asset")
            rows.append({"scene": sid, "asset": None, "error": "scene-json-missing"})
            continue
        if text is None:
            log(f"  [跳过] 剧本 data/story/{asset}.txt 还没镜像（先跑 fetch_story）")
            rows.append({"scene": sid, "asset": asset, "error": "story-txt-missing"})
            continue

        refs = parse_script(text)
        resolver.ensure_audio_index(refs)
        needs = build_needs(refs, resolver)
        available = _available(needs)
        have = set(available)
        todo = [n for n in needs if n.local not in have]
        by_cat = Counter(n.cat for n in todo)
        log(f"  asset {asset}：引用 bg={len(refs.background)} img={len(refs.image)} "
            f"char={len(refs.character)} sound={len(refs.sound)} music={len(refs.music)}")
        log(f"  去重 {len(needs)} 个资产，本地已有 {len(have)}，待补 {len(todo)}" +
            ("：" + "  ".join(f"{k}={v}" for k, v in sorted(by_cat.items())) if todo else ""))
        if args.dry_run:
            for n in todo:
                log(f"    {n.cat:10s} {n.key:44s} -> {n.local}")
            rows.append({"scene": sid, "asset": asset, "required": len(needs),
                         "have": len(have), "todo": len(todo), "downloaded": 0,
                         "missing": len(todo), "bytes": 0, "dryRun": True,
                         **_portrait_report(needs, available)})
            continue

        done = run_downloads(http, todo, limit=args.limit)
        # 中断后文件可能已保存、清单还未写入。重试时为已校验的本地文件补登记。
        downloaded = _available(done.values())
        available.update(downloaded)
        record_manifest(manifest, needs, available)
        save_manifest(manifest)

        new_bytes = sum(file.stat().st_size for file in downloaded.values())
        missing = [n for n in needs if n.local not in available]
        row = {
            "scene": sid, "asset": asset,
            "required": len(needs), "have": len(have),
            "downloaded": len(downloaded), "bytes": new_bytes,
            "missing": len(missing),
            "missing_keys": [f"{n.cat}:{n.key}" for n in missing][:60],
            **_portrait_report(needs, available),
        }
        rows.append(row)
        log(f"  补下 {len(downloaded)} 个 / {human(new_bytes)}"
            f"；仍缺 {len(missing)} 个" +
            ("：" + ", ".join(row["missing_keys"][:8]) if missing else ""))
    return rows


def save_scene_coverage(rows: list[dict]) -> None:
    p = ASSETS / "coverage_scenes.json"
    old = {}
    if p.is_file():
        try:
            old = json.loads(p.read_text(encoding="utf-8")).get("scenes") or {}
        except (json.JSONDecodeError, OSError):
            old = {}
    for row in rows:
        old[row.get("scene") or "?"] = row
    atomic_write_json(p, {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "note": "--scene 逐个剧本扫描后补下的资产（只补本地缺的）",
        "total_downloaded": sum(r.get("downloaded", 0) for r in old.values()),
        "total_bytes": sum(r.get("bytes", 0) for r in old.values()),
        "scenes": old,
    })
    log(f"  章节覆盖率 -> {p}")


# --------------------------------------------------------------------------- #
# --all 全量镜像
# --------------------------------------------------------------------------- #

def all_backgrounds(http: Http, idx: Indexes) -> list[Need]:
    kids = http.manifest_children(idx.ver, "avg/backgrounds") or []
    needs = []
    for k in kids:
        if k.get("nodeType") != "file":
            continue
        name = k["name"]
        urls = [f"{CDN}/avg/background/{name.lower()}.png"]
        if name.lower() != name:
            urls.append(f"{CDN}/avg/background/{name}.png")
        needs.append(Need("background", name, urls, f"background/{name}.png"))
    return needs


def all_images(http: Http, idx: Indexes) -> list[Need]:
    kids = http.manifest_children(idx.ver, "avg/images") or []
    needs = []
    for k in kids:
        if k.get("nodeType") != "file":
            continue
        name = k["name"]
        urls = [f"{CDN}/avg/images/{name}.png"]
        if name.lower() != name:
            urls.append(f"{CDN}/avg/images/{name.lower()}.png")
        needs.append(Need("image", name, urls, f"images/{name}.png"))
    return needs


def _audio_needs(idx: Indexes, variables: dict | None = None) -> tuple[list[Need], list[Need]]:
    """全库保留 CDN 索引，补入剧本指定的目录。按完整路径合并别名及跨目录同名文件。"""
    if variables is None:
        variables = _story_variables()
    paths = {}
    for index in (idx.sound, idx.music):
        for name, value in index.items():
            if path := _audio_path(value):
                paths.setdefault(path, name)
    for name, path in story_audio_paths(variables).items():
        paths.setdefault(path, name)
    sounds, music = [], []
    for path, name in sorted(paths.items()):
        # PlayMusic 也能引用 dialog 下的文件，实际目录决定落盘位置。
        if path.startswith(AUDIO_ROOT + "music/"):
            music.append(_audio_need("music", name, path))
        else:
            sounds.append(_audio_need("audio", name, path))
    return sounds, music


def all_audio(idx: Indexes, variables: dict | None = None) -> list[Need]:
    return _audio_needs(idx, variables)[0]


def all_music(idx: Indexes, variables: dict | None = None) -> list[Need]:
    return _audio_needs(idx, variables)[1]


def all_characters(characters: dict, resolver: Resolver | None = None, *,
                   with_expressions: bool = False) -> list[Need]:
    """全量镜像默认保留原体积。启用可选项后再把独立脸片加入任务。"""
    bodies = [char_need(image) for _group, image in character_files(characters)]
    if not with_expressions:
        return bodies
    seen = {need.local.lower() for need in bodies}
    for group, meta in characters.items():
        if not isinstance(meta, dict):
            continue
        for item in meta.get("array") or []:
            face = portrait_assets.expression_path(meta, item)
            if not face or not portrait_assets.valid_path(face) or face.lower() in seen:
                continue
            if face.split("/")[1].lower() != group.lower():
                continue
            seen.add(face.lower())
            bodies.append(char_need(face.removeprefix("characters/").removesuffix(".png"),
                                    expression=True))
    return bodies


def _char_report_path() -> Path:
    return ASSETS / "coverage_characters.json"


def _char_missing_path() -> Path:
    return ASSETS / "missing_characters.json"


def load_json_or(path: Path, default):
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return default


def save_char_missing(needs: list[Need], failures: dict[str, str]) -> dict:
    """累积失败清单：这次补上的条目从清单里删掉，上游真缺的单独标记。"""
    path = _char_missing_path()
    old = load_json_or(path, {})
    entries: dict[str, dict] = old.get("assets") or {}
    for local, reason in failures.items():
        entries[local] = {
            "path": local,
            "reason": reason,
            "upstream_missing": reason.startswith("404"),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    for need in needs:
        if need.local not in failures:
            entries.pop(need.local, None)
    up = {k: v for k, v in entries.items() if v.get("upstream_missing")}
    other = {k: v for k, v in entries.items() if not v.get("upstream_missing")}
    report = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "note": "upstream_missing = 上游 404（真缺）；others = 没下到/内容不合格（可重跑）",
        "count": len(entries),
        "upstream_missing_count": len(up),
        "other_count": len(other),
        "assets": dict(sorted(entries.items())),
    }
    atomic_write_json(path, report)
    return report


def _char_progress(needs: list[Need], available: dict[str, Path]) -> tuple[int, int, int]:
    have = bad = 0
    for need in needs:
        if need.local in available:
            have += 1
        elif (ASSETS / need.local).is_file():
            bad += 1
    return have, bad, len(needs)


def run_old_cg(http: Http, manifest: dict) -> dict:
    """``--old-cg``：补 188 张老 CG 背景。

    引擎的 ``datas_back`` 里有一批 2019-2020 年的老 CG 只在 ``media.prts.wiki``
    的哈希目录下（``/<x>/<xy>/Avg_<name>.png``），torappu 的
    ``assets/avg/images`` 里没有，所以 ``--all`` 也补不到。它们会让老章节
    断网时背景发白，这里按 ``data/sim/sim-data.json`` 的 back 表里仍是 http
    的条目把图拉下来，落成 ``images/<key>.png``，下次 build_sim_data 就会
    认出本地路径。
    """
    sim = config.DATA / "sim" / "sim-data.json"
    log("\n---- 老 CG 背景（media.prts.wiki）----")
    if not sim.is_file():
        log(f"  [跳过] 找不到 {sim}（先跑 pipeline/build_sim_data.py）")
        return {}
    try:
        back = (json.loads(sim.read_text(encoding="utf-8")).get("back") or {})
    except (json.JSONDecodeError, OSError) as exc:
        log(f"  [跳过] 读不了 {sim}: {exc}")
        return {}
    remote = {k: v for k, v in back.items() if str(v).startswith("http")}
    log(f"  back 表里还有 {len(remote)} 个线上地址")
    if not remote:
        return {"required": 0, "downloaded": 0}
    needs = []
    for key, url in sorted(remote.items()):
        if not re.match(r"^https?://media\.prts\.wiki/", url):
            log(f"  [跳过] 非 media.prts.wiki：{key} -> {url}")
            continue
        needs.append(Need("image", key, [url], f"images/{key}.png"))
    have = sum(1 for n in needs if asset_valid(ASSETS / Path(n.local)))
    log(f"  需要 {len(needs)} 张，本地已有 {have}，待下 {len(needs) - have}")
    http.stats = Stats()
    done = run_downloads(http, needs)
    record_manifest(manifest, done.values())
    bad = [n for n in needs if not asset_valid(ASSETS / Path(n.local))]
    if bad:
        log(f"  ⚠ 仍缺 {len(bad)} 张：" + ", ".join(n.key for n in bad[:8]))
    else:
        log("  ✅ 全部到位")
    return {"required": len(needs), "downloaded": http.stats.ok,
            "skipped": http.stats.skip, "missing": len(bad),
            "bytes": http.stats.nbytes}


def run_sample_chars(http: Http, characters: dict, args, manifest: dict) -> dict:
    """``--all-chars --sample N``：真下 N 组的立绘，量平均体积 + 实际吞吐，再外推。

    抽样按组名等距取，避免老是命中同一批活动；下到的文件直接留在镜像里（不浪费）。
    """
    files = all_characters(characters, with_expressions=getattr(args, "with_expressions", False))
    groups = sorted({need.local.split("/")[1] for need in files})
    n = max(1, args.sample)
    step = max(1, len(groups) // n)
    picked = groups[::step][:n]
    picked_set = set(picked)
    needs = [need for need in files if need.local.split("/")[1] in picked_set]
    log(f"\n  == 采样 {len(picked)} 组（等距抽组名）/ {len(needs)} 张 PNG ==")
    before = {n.local for n in needs if need_file(n)}
    http.stats = Stats()
    t0 = time.monotonic()
    done = run_downloads(http, needs)
    elapsed = max(time.monotonic() - t0, 0.01)
    record_manifest(manifest, done.values())
    save_manifest(manifest)

    sizes = [file.stat().st_size for n in needs if (file := need_file(n))]
    avg = sum(sizes) / len(sizes) if sizes else 0
    fresh = [n for n in needs if n.local not in before]
    fresh_ok = [file for n in fresh if (file := need_file(n))]
    fresh_bytes = sum(file.stat().st_size for file in fresh_ok)
    req_rate = len(fresh) / elapsed if fresh else 0.0
    byte_rate = fresh_bytes / elapsed

    all_files = len(files)
    have, bad, total = _char_progress(files, _available(files))
    est = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "groups": len(groups),
        "sample_groups": len(picked),
        "sample_files": len(needs),
        "per_category": per_category(needs),
        "sample_files_ok": len(sizes),
        "sample_avg_bytes": round(avg),
        "sample_median_bytes": sorted(sizes)[len(sizes) // 2] if sizes else 0,
        "sample_min_bytes": min(sizes) if sizes else 0,
        "sample_max_bytes": max(sizes) if sizes else 0,
        "sample_downloaded": len(fresh_ok),
        "sample_skipped": len(before),
        "sample_bytes": fresh_bytes,
        "sample_seconds": round(elapsed, 2),
        "measured_req_per_s": round(req_rate, 2),
        "measured_mb_per_s": round(byte_rate / 1024 ** 2, 2),
        "total_files": all_files,
        "already_have": have,
        "invalid_local": bad,
        "to_fetch": total - have,
        "projected_bytes": round(avg * all_files),
        "projected_remaining_bytes": round(avg * (total - have)),
        "projected_seconds_by_rate": round((total - have) / req_rate) if req_rate else None,
        "configured": {
            "workers": http.gate.start, "max_workers": http.gate.max_limit,
            "min_interval": http.min_interval, "cooldown": http.gate.cool,
        },
        "groups_sample": picked[:10],
    }
    log(f"    平均 {human(est['sample_avg_bytes'])}/张"
        f"（中位 {human(est['sample_median_bytes'])}，"
        f"{human(est['sample_min_bytes'])}–{human(est['sample_max_bytes'])}）")
    log(f"    样本实测：新下 {est['sample_downloaded']} 张 / {human(fresh_bytes)}"
        f" / {elapsed:.1f}s -> {est['measured_req_per_s']} req/s, "
        f"{est['measured_mb_per_s']} MB/s")
    log(f"    全量：{est['groups']} 组 -> {est['total_files']} 张；"
        f"已下 {have}，待下 {est['to_fetch']}")
    log(f"    推算总体积 {human(est['projected_bytes'])}，"
        f"剩余 {human(est['projected_remaining_bytes'])}"
        f"（F: 盘空闲 {free_gb():.0f} GB）")
    if est["projected_seconds_by_rate"]:
        log(f"    按样本速率推算剩余耗时 ≈ {fmt_dur(est['projected_seconds_by_rate'])}"
            f"（节流下限 {fmt_dur(est['to_fetch'] * http.min_interval)}）")
    report = load_json_or(_char_report_path(), {})
    report["estimate"] = est
    report["generated"] = est["generated"]
    atomic_write_json(_char_report_path(), report)
    return est


def run_all_chars(http: Http, characters: dict, args, manifest: dict) -> dict:
    """``--all-chars``：把 character.json 里全部立绘镜像到本地。

    分批跑（默认 300 组一批），每批落一次 manifest + 报告；中断后重跑按
    「已存在且校验通过就跳过」接着来。
    """
    with_expressions = getattr(args, "with_expressions", False)
    need_all = all_characters(characters, with_expressions=with_expressions)
    counts = Counter(n.cat for n in need_all)
    log(f"  立绘清单：{len(characters)} 组，{counts['character']} 张立绘，"
        f"{counts['expression']} 张拆分表情（按真实文件去重）")
    available = _available(need_all)
    have, bad, total = _char_progress(need_all, available)
    log(f"  本地已有 {have} / {total}（无效 {bad} 个，会重下），待下 {total - have}")
    if args.dry_run:
        for need in need_all:
            if need.local not in available:
                log(f"    {need.cat:10s} {need.key:52s} -> {need.local}")
        return {"dryRun": True, "required": total, "have": have, "todo": total - have,
                "per_category": per_category(need_all, available)}

    groups_of: dict[str, list[Need]] = defaultdict(list)
    for need in need_all:
        groups_of[need.local.split("/")[1]].append(need)
    groups = sorted(groups_of)
    batch_size = max(1, args.batch)
    batches = [groups[i:i + batch_size] for i in range(0, len(groups), batch_size)]
    if args.max_batches > 0:
        batches = batches[:args.max_batches]
    log(f"  分批：{len(batches)} 批 × {batch_size} 组"
        + (f"（--max-batches {args.max_batches} 只跑前 {len(batches)} 批）" if args.max_batches else ""))

    report_path = _char_report_path()
    report = load_json_or(report_path, {})
    # 清掉上次全量扫描结果，途中中断时保留各批次实际进度。
    report.pop("per_category", None)
    report.update({
        "mode": "all-chars",
        "groups_total": len(groups),
        "files_total": len(need_all),
        "with_expressions": with_expressions,
        "configured": {
            "workers": args.workers or DEF_WORKERS,
            "max_workers": args.max_workers or DEF_MAX_WORKERS,
            "min_interval": args.min_interval if args.min_interval is not None else DEF_MIN_INTERVAL,
            "cooldown": args.cooldown if args.cooldown is not None else DEF_COOLDOWN,
            "batch": batch_size,
        },
    })
    rows: list[dict] = []
    totals = Counter()
    upstream = Counter()
    t_all = time.monotonic()

    for bi, batch in enumerate(batches, 1):
        batch_needs = [n for g in batch for n in groups_of[g]]
        log(f"\n---- 批 {bi}/{len(batches)}（{len(batch)} 组 / {len(batch_needs)} 张）----")
        http.stats = Stats()
        t0 = time.monotonic()
        done = run_downloads(http, batch_needs, available=available)
        elapsed = time.monotonic() - t0
        available.update(_available(n for n in done.values() if n.local not in available))
        record_manifest(manifest, done.values(), available)
        save_manifest(manifest)

        failures = {}
        for need in batch_needs:
            if need.local in available:
                continue
            reason = need.note or "not-downloaded"
            failures[need.local] = reason
            if reason.startswith("404"):
                upstream[need.cat] += 1
        miss = save_char_missing(batch_needs, failures)

        have_b, bad_b, _ = _char_progress(batch_needs, available)
        row = {
            "batch": bi,
            "groups": len(batch),
            "files": len(batch_needs),
            "per_category": per_category(batch_needs, available),
            "downloaded": http.stats.ok,
            "skipped": http.stats.skip,
            "missing": http.stats.missing,
            "corrupt": http.stats.corrupt,
            "fail": http.stats.fail,
            "have": have_b,
            "invalid": bad_b,
            "bytes": http.stats.ok_bytes,
            "seconds": round(elapsed, 1),
            "retries": http.stats.retries,
            "throttles": http.gate.throttles,
            "gate_limit": http.gate.limit,
        }
        rows.append(row)
        for k in ("downloaded", "skipped", "missing", "corrupt", "fail", "bytes"):
            totals[k] += row[k]
        log(f"  批 {bi} 完成：新下 {row['downloaded']}，跳过 {row['skipped']}，"
            f"缺 {row['missing']}，坏 {row['corrupt']}，失败 {row['fail']}，"
            f"{human(row['bytes'])} / {row['seconds']}s"
            f"（累计 {human(totals['bytes'])}，限流 {row['throttles']} 次，"
            f"并发 {row['gate_limit']}）")
        if miss["count"]:
            log(f"  失败清单 {miss['count']} 条" +
                (f"（上游真缺 {miss['upstream_missing_count']}）" if miss["upstream_missing_count"] else ""))

        report["batches"] = rows
        report["totals"] = {
            "downloaded": totals["downloaded"], "skipped": totals["skipped"],
            "missing": totals["missing"], "corrupt": totals["corrupt"],
            "fail": totals["fail"], "bytes": totals["bytes"],
            "seconds": round(time.monotonic() - t_all, 1),
        }
        report["missing_upstream"] = miss["upstream_missing_count"]
        report["missing_other"] = miss["other_count"]
        report["generated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        atomic_write_json(report_path, report)

    have, bad, total = _char_progress(need_all, available)
    run_summary = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "downloaded": totals["downloaded"], "skipped": totals["skipped"],
        "missing": totals["missing"], "corrupt": totals["corrupt"],
        "fail": totals["fail"], "bytes": totals["bytes"],
        "seconds": round(time.monotonic() - t_all, 1),
        "throttles": http.gate.throttles,
        "batches": rows,
    }
    report["per_category"] = per_category(need_all, available)
    history = report.get("runs") or []
    history.append(run_summary)
    report["runs"] = history
    report["cumulative"] = {
        "downloaded": sum(r.get("downloaded", 0) for r in history),
        "bytes": sum(r.get("bytes", 0) for r in history),
        "missing": sum(r.get("missing", 0) for r in history),
    }
    atomic_write_json(report_path, report)
    log(f"\n  == 立绘镜像汇总 ==")
    log(f"    组 {len(groups)} / 文件 {total}；本地有效 {have}，缺 {total - have}（无效 {bad}）")
    log(f"    本次新下 {totals['downloaded']} 张 / {human(totals['bytes'])}，"
        f"跳过 {totals['skipped']}，坏文件拦截 {totals['corrupt']}，失败 {totals['fail']}")
    log(f"    限流触发 {http.gate.throttles} 次，当前并发 {http.gate.limit}")
    log(f"    报告 -> {report_path}")
    return {"required": total, "have": have, "missing": total - have,
            "upstream": dict(upstream), "per_category": report["per_category"],
            "downloaded": totals["downloaded"], "bytes": totals["bytes"],
            "throttles": http.gate.throttles}


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #

def pil_verify(limit: int = 5, scan_all: bool = False) -> None:
    from PIL import Image

    files = sorted(ASSETS.rglob("*.png"))
    if not files:
        log("  PIL 校验：data/assets 下没有 png")
        return
    pick = files if scan_all else files[:limit]
    log(f"  PIL 校验：{'全部 ' + str(len(files)) if scan_all else '抽查 ' + str(len(pick))} 个 png")
    bad = []
    for f in pick:
        try:
            with Image.open(f) as im:
                im.verify()
            with Image.open(f) as im:
                log(f"    {im.size[0]:5d} x {im.size[1]:5d}  {im.mode:5s}  "
                    f"{human(f.stat().st_size):>9s}  {f.relative_to(ASSETS).as_posix()}")
        except Exception as exc:  # noqa: BLE001
            bad.append((f, repr(exc)))
    for f, err in bad:
        log(f"    BAD {f.relative_to(ASSETS).as_posix()}  {err}")
    log(f"  PIL 校验：{'全部通过' if not bad else f'{len(bad)} 个坏文件'}")


def dir_size(path: Path) -> tuple[int, int]:
    total = files = 0
    for root, _dirs, names in os.walk(path):
        for n in names:
            fp = Path(root) / n
            try:
                total += fp.stat().st_size
                files += 1
            except OSError:
                pass
    return files, total


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="演出资产镜像（PRTS CDN -> data/assets/）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--meta", action="store_true", help="只拉 character.json / metadata.json")
    ap.add_argument("--event", action="append", default=[],
                    help="活动 id（如 act53side），可重复")
    ap.add_argument("--require-complete", action="store_true", help="下载未补齐时返回失败，供准备页重试")
    ap.add_argument("--allow-upstream-missing", action="store_true",
                    help="全库下载时允许所有候选均为 404 的文件，仍报告网络和内容错误")
    ap.add_argument("--allow-missing-expressions", action="store_true",
                    help="选章允许先用底图播放，仍在报告里列出未补齐的表情")
    ap.add_argument("--scene", action="append", default=[],
                    help="章节 sceneId（如 ak_activities_act5d0_level_act5d0_01_beg），"
                         "扫描该章剧本只补本地缺的资产；可重复")
    ap.add_argument("--all", action="store_true", help="全量镜像 background/images/audio/music")
    ap.add_argument("--with-characters", action="store_true",
                    help="--all 时连全部立绘一起拉（很占盘，好几 GB）")
    ap.add_argument("--with-expressions", action="store_true",
                    help="--all-chars 或 --all --with-characters 同时下载所有拆分表情")
    ap.add_argument("--all-chars", action="store_true",
                    help="只镜像 character.json 里的全部立绘（分批 + 保守限流）")
    ap.add_argument("--sample", type=int, default=0,
                    help="--all-chars 只抽样 N 组，报告平均体积 / 总体积 / 耗时推算")
    ap.add_argument("--old-cg", action="store_true",
                    help="补 188 张只在 media.prts.wiki 上的老 CG 背景（离线兜底）")
    ap.add_argument("--batch", type=int, default=300,
                    help="--all-chars 每批多少组（默认 300）")
    ap.add_argument("--max-batches", type=int, default=0,
                    help="--all-chars 最多跑几批（0=全部）")
    ap.add_argument("--workers", type=int, default=0,
                    help=f"初始并发（默认 {DEF_WORKERS}；旧的全量模式曾经用 8）")
    ap.add_argument("--max-workers", type=int, default=0,
                    help=f"并发恢复上限（默认 {DEF_MAX_WORKERS}，硬上限 {MAX_WORKERS}）")
    ap.add_argument("--min-interval", type=float, default=None,
                    help=f"全局最小请求间隔秒（默认 {DEF_MIN_INTERVAL}；0 关闭节流）")
    ap.add_argument("--cooldown", type=float, default=None,
                    help=f"429/503 冷却秒数（默认 {DEF_COOLDOWN}）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件（调试用）")
    ap.add_argument("--dry-run", action="store_true", help="只解析需求，不下载")
    ap.add_argument("--verify", action="store_true", help="PIL 校验已下载图片")
    ap.add_argument("--verify-all", action="store_true", help="PIL 校验全部图片")
    ap.add_argument("--refresh-index", action="store_true", help="强制重建 CDN 文件名索引")
    args = ap.parse_args(argv)

    ASSETS.mkdir(parents=True, exist_ok=True)
    t_start = time.monotonic()
    log(f"== terrastory 演出资产镜像 ==  {time.strftime('%Y-%m-%d %H:%M:%S')}")
    log(f"   目标目录 {ASSETS}")

    if args.verify or args.verify_all:
        pil_verify(limit=5, scan_all=args.verify_all)
        files, size = dir_size(ASSETS)
        log(f"   data/assets: {files} 个文件 / {human(size)}")
        return 0

    workers = max(1, min(args.workers or DEF_WORKERS, MAX_WORKERS))
    max_workers = max(workers, min(args.max_workers or DEF_MAX_WORKERS, MAX_WORKERS))
    min_interval = DEF_MIN_INTERVAL if args.min_interval is None else max(0.0, args.min_interval)
    cooldown = DEF_COOLDOWN if args.cooldown is None else max(0.0, args.cooldown)
    http = Http(workers=workers, max_workers=max_workers,
                min_interval=min_interval, cooldown=cooldown)
    log(f"   并发 {workers}（恢复上限 {max_workers}），全局最小间隔 {min_interval:.2f}s，"
        f"重试 {http.retries} 次 {list(http.backoff)}s，"
        f"429/503 -> 并发1 + 冷却 {cooldown:.0f}s")

    manifest = load_manifest()
    manifest["cdn"] = CDN
    manifest.setdefault("assets", {})

    need_meta = args.meta or args.event or args.all or args.scene or args.all_chars
    characters: dict = {}
    if need_meta:
        characters, _metadata = fetch_meta(http)
        for label in ("character.json", "metadata.json"):
            p = ASSETS / label
            if p.is_file():
                manifest["assets"][label] = {
                    "url": f"{CDN}/avg/{label}", "path": label,
                    "bytes": p.stat().st_size, "cat": "metadata", "key": label, "refs": 1,
                }
    if args.meta and not (args.event or args.all or args.scene or args.all_chars):
        save_manifest(manifest)
        files, size = dir_size(ASSETS)
        log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
            f"用时 {time.monotonic() - t_start:.1f}s")
        return 0

    # ---- 全量立绘（--all-chars，分批 + 保守限流）------------------------- #
    if args.all_chars:
        if not characters:
            log("  [跳过] 没有 character.json")
            return 1
        if args.sample:
            run_sample_chars(http, characters, args, manifest)
            files, size = dir_size(ASSETS)
            log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
                f"用时 {time.monotonic() - t_start:.1f}s"
                f"（限流触发 {http.gate.throttles} 次，当前并发 {http.gate.limit}）")
            return 0
        report = run_all_chars(http, characters, args, manifest)
        missing = report.get("missing", 0)
        if args.allow_missing_expressions:
            missing -= report["per_category"].get("expression", {}).get("missing", 0)
        if args.allow_upstream_missing:
            count = sum(n for cat, n in report.get("upstream", {}).items()
                        if not (cat == "expression" and args.allow_missing_expressions))
            if count:
                log(f"  上游暂无 {count} 张立绘或表情，缺失清单已保留。")
            missing -= count
        if args.require_complete and missing > 0:
            log("立绘或表情尚未补齐。")
            return 1
        files, size = dir_size(ASSETS)
        log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
            f"用时 {time.monotonic() - t_start:.1f}s"
            f"（限流触发 {http.gate.throttles} 次，当前并发 {http.gate.limit}）")
        return 0

    # ---- 按章节补（--scene）--------------------------------------------- #
    if args.scene:
        rows = run_scenes(http, characters, args, manifest)
        if not args.dry_run:
            save_scene_coverage(rows)
        save_manifest(manifest)
        n_new = sum(r.get("downloaded", 0) for r in rows)
        n_bytes = sum(r.get("bytes", 0) for r in rows)
        n_miss = sum(r.get("missing", 0) for r in rows)
        log(f"\n  == 章节补镜像汇总 ==")
        for r in rows:
            if r.get("error"):
                log(f"    {r['scene']:56s} 跳过（{r['error']}）")
                continue
            log(f"    {r['scene']:56s} 需求 {r.get('required', 0):4d}  "
                f"已有 {r.get('have', 0):4d}  新下 {r.get('downloaded', 0):4d}  "
                f"仍缺 {r.get('missing', 0):3d}  {human(r.get('bytes', 0))}")
        log(f"    合计新下 {n_new} 个 / {human(n_bytes)}，仍缺 {n_miss} 个")
        missing_faces = sum(r.get("per_category", {}).get("expression", {}).get("missing", 0)
                            for r in rows)
        if missing_faces:
            log(f"    拆分表情缺 {missing_faces} 张，可先用原立绘播放。")
        blocking = n_miss - missing_faces if args.allow_missing_expressions else n_miss
        if args.require_complete and (blocking or any(row.get("error") for row in rows)):
            log("选章演出素材尚未补齐。")
            return 1
        if not (args.event or args.all):
            files, size = dir_size(ASSETS)
            log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
                f"用时 {time.monotonic() - t_start:.1f}s")
            return 0

    # ---- 活动 ----------------------------------------------------------- #
    if args.event or args.all:
        variables = _story_variables(fetch_missing=not args.dry_run)
    if args.event:
        idx = Indexes(http)
        if args.refresh_index:
            idx.build()
        resolver = Resolver(characters, idx, variables)
        for event in args.event:
            log(f"\n---- 活动 {event} ----")
            scripts, scripts_missing = fetch_event_scripts(http, event)
            refs = Refs()
            for text in scripts.values():
                refs.merge(parse_script(text))
            refs_total = sum(sum(getattr(refs, n).values()) for n in
                             ("background", "image", "character", "sound", "music"))
            log(f"  引用：bg={len(refs.background)} img={len(refs.image)} "
                f"char={len(refs.character)} sound={len(refs.sound)} "
                f"music={len(refs.music)} effect={len(refs.effect)}（去重后）")

            resolver.ensure_audio_index(refs)
            needs = build_needs(refs, resolver)
            log(f"  去重后需要 {len(needs)} 个文件")
            if args.dry_run:
                for n in needs:
                    log(f"    {n.cat:10s} {n.key:42s} -> {n.local}")
                continue

            done = run_downloads(http, needs, limit=args.limit)
            record_manifest(manifest, done.values())
            save_manifest(manifest)
            missing_report = write_missing(event, needs, resolver.unresolved,
                                           refs.effect, scripts_missing)
            per_chapter = chapter_coverage(scripts, resolver)
            cov = write_coverage(event, needs, refs_total, refs.effect, per_chapter)

            log(f"\n  == {event} 覆盖率 ==")
            for cat, row in cov["per_category"].items():
                log(f"    {cat:11s} 需求 {row['required']:4d}  "
                    f"已下载 {row['downloaded']:4d}  缺失 {row['missing']:3d}  "
                    f"{human(row['bytes'])}")
            t = cov["total"]
            log(f"    {'合计':9s} 需求 {t['required']:4d}  已下载 {t['downloaded']:4d}  "
                f"缺失 {t['missing']:3d}  {human(t['bytes'])}")
            log(f"    引擎特效（无独立文件）{len(refs.effect)} 种；"
                f"missing.json 记录 {missing_report['missing_count']} 条缺失 + "
                f"{missing_report['skipped_count']} 条跳过")

            log(f"\n  == 逐章（章内去重）==")
            bad_chapters = 0
            for fname, row in per_chapter.items():
                flag = "" if row["missing"] == 0 else "  <-- " + ", ".join(row["missing_keys"])
                if row["missing"]:
                    bad_chapters += 1
                log(f"    {fname[:-4]:34s} 需求 {row['required']:3d}  "
                    f"已下载 {row['downloaded']:3d}  缺失 {row['missing']:2d}{flag}")
            log(f"    {len(per_chapter)} 章中 {len(per_chapter) - bad_chapters} 章资产齐全")
            missing = t["missing"]
            if args.allow_missing_expressions:
                missing -= cov["per_category"].get("expression", {}).get("missing", 0)
            if args.require_complete and (missing or scripts_missing):
                log("活动演出素材尚未补齐。")
                return 1

    # ---- 老 CG 背景（--old-cg）------------------------------------------ #
    if args.old_cg:
        run_old_cg(http, manifest)
        save_manifest(manifest)
        files, size = dir_size(ASSETS)
        log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
            f"用时 {time.monotonic() - t_start:.1f}s")
        return 0

    # ---- 全量 ----------------------------------------------------------- #
    if args.all:
        idx = Indexes(http)
        if not idx.load() or args.refresh_index:
            idx.build()
        else:
            log(f"  索引：命中缓存（{len(idx.sound)} 音效 / {len(idx.music)} 音乐）")
            if not idx.ver:
                idx.load_version()

        sounds, music = _audio_needs(idx, variables)
        scopes: list[tuple[str, list[Need]]] = [
            ("background", all_backgrounds(http, idx)),
            ("image", all_images(http, idx)),
            ("audio", sounds),
            ("music", music),
        ]
        if args.with_characters:
            portraits = all_characters(characters, with_expressions=args.with_expressions)
            for cat in PORTRAITS:
                scopes.append((cat, [n for n in portraits if n.cat == cat]))

        incomplete = []
        for cat, needs in scopes:
            if not needs:
                if cat != "expression":
                    incomplete.append(f"{cat} 索引为空")
                continue
            log(f"\n---- 全量 {cat} ({len(needs)}) ----")
            work = needs[:args.limit] if args.limit else needs
            if args.dry_run:
                log(f"  dry-run: {len(work)} 个（例：{work[0].local}）")
                continue
            http.stats = Stats()
            done = run_downloads(http, work)
            record_manifest(manifest, done.values())
            save_manifest(manifest)
            if cat == "expression" and args.allow_missing_expressions:
                continue
            # done 含失败任务，只有实际校验通过或可靠复用的文件才算成功。
            st = http.stats
            if st.missing:
                log(f"  {cat} 上游暂无 {st.missing} 个文件（所有候选 404）")
            errors = len(work) - st.ok - st.skip - (st.missing if args.allow_upstream_missing else 0)
            if errors:
                incomplete.append(f"{cat} 缺 {errors} 个（下载失败 {st.fail}，损坏 {st.corrupt}）")
        if incomplete:
            log("全量下载未补齐，重试会复用已下载文件。" + "，".join(incomplete))
            if args.require_complete and not args.dry_run:
                return 1

    # ---- 收尾 ----------------------------------------------------------- #
    save_manifest(manifest)
    files, size = dir_size(ASSETS)
    log(f"\n完成：data/assets {files} 个文件 / {human(size)}  "
        f"用时 {time.monotonic() - t_start:.1f}s"
        f"（限流触发 {http.gate.throttles} 次，当前并发 {http.gate.limit}）")
    if args.verify:
        pil_verify(limit=5, scan_all=args.verify_all)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
