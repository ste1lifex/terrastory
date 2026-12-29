#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""补齐演出用的剧本原文（``data/story/<asset>.txt``）。

为什么需要这一步
----------------
演出宿主页 ``web/sim/host.html`` 把**原始 ScenarioSimulator 剧本 DSL** 塞进引擎：

    scene = data/library/scene/<sceneId>.json   → 找第一行的 source.asset
    txt   = data/story/<asset>.txt              → 引擎读取的剧本（立绘/背景/音乐/分支）

它和「章节正文」（``data/library/scene``）是两套数据：正文只有台词与说话人，
演出要靠 DSL 里的 ``[Image]`` / ``[PlayMusic]`` / ``[name=...]`` 命令。
以前本脚本没进发布链路（只有开发机手工跑过 ``fetch_story.py``），于是便携包
一进演出就报 ``text 404: story/...``。

源与 ``pipeline/fetch_story.py`` 相同：ArknightsAssets/ArknightsGamedata 的
``cn/gamedata/story``。本脚本只下**本地已镜像章节实际引用的**文件（约 2000 个、
62 MB），不需要预先准备整棵树。先走 raw.githubusercontent.com，失败再走两个
GitHub 镜像（国内网络更常见）。

用法：
    python pipeline/fetch_story_text.py                # 补齐（已存在的跳过）
    python pipeline/fetch_story_text.py --check        # 只报告缺多少，不下载
    python pipeline/fetch_story_text.py --force        # 全部重下
    python pipeline/fetch_story_text.py --workers 8    # 并发（默认 8）
    python pipeline/fetch_story_text.py --retries 4    # 单文件重试次数
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config  # noqa: E402

STORY_DIR = config.DATA / "story"
SCENE_DIR = config.LIBRARY / "scene"

# 顺序就是尝试顺序：官方 raw 优先，两个镜像兜底（内容一致，都是同一个 git 仓库）
SOURCE_BASES = (
    "https://cdn.jsdelivr.net/gh/Kengxxiao/ArknightsGameData@master/zh_CN/gamedata/story/",
    "https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master/"
    "cn/gamedata/story/",
    "https://ghfast.top/https://raw.githubusercontent.com/ArknightsAssets/"
    "ArknightsGamedata/master/cn/gamedata/story/",
    "https://gh-proxy.com/https://raw.githubusercontent.com/ArknightsAssets/"
    "ArknightsGamedata/master/cn/gamedata/story/",
)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory-story/1.0"
TIMEOUT = 10.0

_print_lock = threading.Lock()
_last_req = [0.0]
_throttle_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def throttle(min_interval: float) -> None:
    """全局最小请求间隔，别把 GitHub / 镜像打急眼。"""
    if min_interval <= 0:
        return
    with _throttle_lock:
        wait = min_interval - (time.time() - _last_req[0])
        if wait > 0:
            time.sleep(wait)
        _last_req[0] = time.time()


def script_asset(value: str) -> bool:
    # 干员档案、模组和集成战略的静态记录引用 Excel 路径或纯文本，并非模拟器脚本。
    return bool(re.fullmatch(r"(?:activities|obt)/[\w-]+(?:/[\w-]+)*", value))


def scene_assets(selected: set[str] | None = None) -> dict[str, str]:
    """asset（``obt/guide/beg/0_welcome_to_guide``）-> 首个引用它的 sceneId。

    只读 ``data/library/scene``：包内没有别的地方能可靠列出「这一版镜像到底
    要演哪些章」。同一个 asset 被多章引用时只记第一个，下载一次就够。
    """
    if not SCENE_DIR.is_dir():
        raise SystemExit(
            f"缺少 {SCENE_DIR}（先跑 pipeline/fetch_library.py 或 bootstrap 的 library 步骤）")
    out: dict[str, str] = {}
    files = sorted(p for p in SCENE_DIR.glob("*.json") if not selected or p.stem in selected)
    if not files:
        raise SystemExit(f"{SCENE_DIR} 是空的（先下载剧情库）")
    for p in files:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log(f"  ! 跳过损坏的章节 {p.name}：{exc}")
            continue
        for line in d.get("lines") or []:
            asset = str(((line.get("source") or {}).get("asset")) or "").strip()
            if script_asset(asset) and asset not in out:
                out[asset] = str(d.get("id") or p.stem)
                # 一章只会用到它自己的那份剧本；继续扫下一行只是为了兼容
                # 极少数一章挂多份 asset 的章节
    return out


def target_of(asset: str) -> Path:
    return STORY_DIR / (asset.replace("\\", "/") + ".txt")


def _http_get(url: str, retries: int) -> bytes:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read()
            if not body:
                raise RuntimeError("empty body")
            return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise
            last = exc
        except Exception as exc:  # noqa: BLE001 - 网络错误是常态
            last = exc
        if attempt + 1 < retries:
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(str(last))


def fetch_one(asset: str, dst: Path, force: bool, retries: int,
              min_interval: float) -> str:
    """返回 ok / skip / missing（上游确实没有）/ error:<原因>。"""
    if not force and dst.is_file() and dst.stat().st_size > 0:
        return "skip"
    quoted = urllib.parse.quote(asset, safe="/")
    last_err = ""
    for base in SOURCE_BASES:
        url = base + quoted + ".txt"
        try:
            throttle(min_interval)
            body = _http_get(url, retries=retries)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                last_err = "404"
                continue        # 同一份仓库换个源也是 404，但镜像可能不是
            last_err = f"HTTP {exc.code}"
            continue
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
        # 镜像偶尔会用 200 返回 HTML 错误页；DSL 一定以 [HEADER( 开头，
        # 不像剧本就别写盘（否则这个坏文件会被「已存在就跳过」永久留下）。
        head = body.lstrip()[:64]
        if not head.startswith(b"[") or b"<html" in head.lower():
            last_err = f"not a story txt ({len(body)} B)"
            continue
        # 原子落盘；目录按 asset 的层级建（data/story/obt/guide/beg/...）
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.write_bytes(body)
        os.replace(tmp, dst)
        return "ok"
    if last_err == "404":
        return "missing"
    return "error:" + (last_err or "unknown")


def _has_audio_variables(obj) -> bool:
    return isinstance(obj, dict) and any(
        isinstance(v, str) and v.lower().startswith("sound_beta_2/") for v in obj.values()
    )


def load_variables(target: Path) -> dict:
    try:
        obj = json.loads(target.read_bytes())  # 同时接受 UTF-8 BOM
    except (ValueError, OSError):
        return {}
    return obj if _has_audio_variables(obj) else {}


def fetch_variables(retries: int, *, target: Path | None = None) -> bool:
    """刷新剧本音频等变量。断网或上游异常时保留原文件。"""
    target = target or STORY_DIR / "story_variables.json"
    for base in SOURCE_BASES:
        try:
            body = _http_get(base + "story_variables.json", retries)
            obj = json.loads(body)
            if not _has_audio_variables(obj):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".json.tmp")
            tmp.write_bytes(body)
            tmp.replace(target)
            return True
        except (ValueError, OSError, RuntimeError):
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="补齐演出用的剧本原文 data/story（只下本地章节实际引用的）")
    ap.add_argument("--scene", action="append", help="只下载指定章节的演出剧本")
    ap.add_argument("--workers", type=int, default=8, help="并发（默认 8）")
    ap.add_argument("--force", action="store_true", help="已存在的也重下")
    ap.add_argument("--check", action="store_true", help="只报告缺多少，不下载")
    ap.add_argument("--retries", type=int, default=3, help="单文件重试次数（默认 3）")
    ap.add_argument("--min-interval", type=float, default=0.05,
                    help="全局最小请求间隔秒（默认 0.05）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个（排障用）")
    ap.add_argument("--out", default="", help="输出目录（默认 data/story，测试用）")
    args = ap.parse_args(argv)

    global STORY_DIR
    if args.out:
        STORY_DIR = Path(args.out).expanduser().resolve()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if args.scene:
        # 单章优先尽快切换镜像，避免逐站长时间等待。
        args.retries = 1
    assets = scene_assets(set(args.scene or ()))
    if args.scene and not assets:
        log("所选章节没有独立的演出剧本，仍可阅读正文。")
        return 1
    todo = sorted(assets)
    if args.limit:
        todo = todo[: args.limit]
    have = [a for a in todo if target_of(a).is_file() and target_of(a).stat().st_size > 0]
    have_set = set(have)
    need = list(todo) if args.force else [a for a in todo if a not in have_set]
    total_bytes = sum(target_of(a).stat().st_size for a in have)
    log(f"[story] 镜像章节引用 {len(assets)} 份剧本 -> {STORY_DIR}")
    log(f"[story] 已有 {len(have)} 份（{total_bytes / 1024 ** 2:.1f} MB）；"
        f"待下载 {len(need)} 份")
    if args.check:
        if need:
            log(f"[story] 缺 {len(need)} 份，例如：")
            for a in need[:10]:
                log("  - " + a)
            return 2
        log("[story] 齐全 ✓")
        return 0
    # 全库更新也可能只有变量表变化。已下载的单章仍可直接复用本地表。
    target = STORY_DIR / "story_variables.json"
    if not args.scene or need or not load_variables(target):
        if not fetch_variables(args.retries):
            log("[story] 未能刷新音频变量，尝试沿用已有数据")
            if args.scene and not load_variables(target):
                return 1
    if not need:
        log("[story] 没有要下的，结束")
        return 0

    t0 = time.time()
    counts = {"ok": 0, "skip": 0, "missing": 0, "error": 0}
    missing: list[str] = []
    errors: list[tuple[str, str]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(fetch_one, a, target_of(a), args.force, args.retries,
                        args.min_interval): a
            for a in need
        }
        for fut in as_completed(futures):
            asset = futures[fut]
            try:
                status = fut.result()
            except Exception as exc:  # noqa: BLE001 - 单文件失败不拖垮全批
                status = "error:" + f"{type(exc).__name__}: {exc}"
            done += 1
            if status.startswith("error:"):
                counts["error"] += 1
                errors.append((asset, status[6:]))
            elif status in counts:
                counts[status] += 1
                if status == "missing":
                    missing.append(asset)
            if done % 50 == 0 or done == len(need):
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                log(f"[{done:>4}/{len(need)}] ok={counts['ok']} "
                    f"skip={counts['skip']} missing={counts['missing']} "
                    f"error={counts['error']} {el:5.1f}s ({rate:.1f}/s)")

    log("")
    log("=" * 62)
    log(f"剧本目录 : {STORY_DIR}")
    log(f"ok/skip  : {counts['ok']} / {counts['skip']}")
    if missing:
        log(f"上游没有 : {len(missing)} 份（这些章的演出会缺剧本）")
        for a in missing[:10]:
            log("  - " + a)
    if errors:
        log(f"失败     : {len(errors)} 份（网络/镜像问题，重跑会接着下）")
        for a, why in errors[:10]:
            log(f"  - {a}: {why[:100]}")
    log(f"elapsed  : {time.time() - t0:.1f}s")
    # 404 是上游缺文件，不算本脚本失败；网络失败才让 bootstrap 重试 / 报错
    if args.scene and (missing or not (STORY_DIR / "story_variables.json").is_file()):
        log("所选章节的演出脚本或声音映射缺失。")
        return 1
    if errors:
        log("")
        log("[story] 网络错误：检查网络（GitHub / 镜像）后重跑，已下载的会跳过。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
