#!/usr/bin/env python
"""重建全站搜索索引（data/search_index.json.gz）。

跑法：
    F:/commuting/envs/glm/Scripts/python.exe pipeline/build_search_index.py
    ... --lang zh

索引结构见 terrastory/search.py。构建会读全部 data/library/scene + media，
首次约 1–3 分钟；之后 app.py 启动/首次搜索直接加载索引，不再扫盘。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import search  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="zh", help="正文语言（默认 zh，中文优先）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    print(f"[search] 构建索引 → {search.INDEX_PATH}", flush=True)
    stats = search.build_index(args.lang, progress=(lambda *_: None) if args.quiet else print)
    print("[search] 完成：" + " · ".join(f"{k}={v}" for k, v in stats.items()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
