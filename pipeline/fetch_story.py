# -*- coding: utf-8 -*-
"""下载全部官方剧情脚本（cn），用于结构分析。

用法：
    python pipeline/fetch_story.py            # 全量
    python pipeline/fetch_story.py --limit 20
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "story"
TREE = ROOT / "_probe" / "scratch" / "story_tree.json"
RAW = ("https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/"
       "master/cn/gamedata/story/")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def get(url: str, retries: int = 4, timeout: int = 40) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
            time.sleep(30.0 if e.code in (429, 503) else 1.5 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    if not TREE.is_file():
        print(f"缺少 {TREE}")
        sys.exit(1)
    tree = json.loads(TREE.read_text(encoding="utf-8"))
    files = [x["path"] for x in tree["tree"]
             if x["type"] == "blob" and x["path"].endswith((".txt", ".json"))]
    if args.limit:
        files = files[: args.limit]
    print(f"[story] {len(files)} 个文件 -> {OUT}", flush=True)

    todo = []
    for rel in files:
        dst = OUT / rel
        if dst.is_file() and dst.stat().st_size > 0:
            continue
        todo.append(rel)
    print(f"[story] 需下载 {len(todo)}（跳过已存在 {len(files) - len(todo)}）", flush=True)

    ok = fail = 0
    errs = []
    t0 = time.time()
    with ThreadPoolExecutor(args.workers) as ex:
        futs = {ex.submit(get, RAW + rel): rel for rel in todo}
        for n, f in enumerate(as_completed(futs), 1):
            rel = futs[f]
            try:
                raw = f.result()
                dst = OUT / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_suffix(dst.suffix + ".tmp")
                tmp.write_bytes(raw)
                tmp.replace(dst)
                ok += 1
            except Exception as e:  # noqa: BLE001
                fail += 1
                if len(errs) < 10:
                    errs.append(f"{rel}: {e}")
            if n % 200 == 0:
                print(f"  {n}/{len(todo)} ok={ok} fail={fail} {time.time()-t0:.0f}s", flush=True)
    print(f"[story] ok={ok} fail={fail} {time.time()-t0:.0f}s", flush=True)
    for e in errs:
        print("  !", e)


if __name__ == "__main__":
    main()
