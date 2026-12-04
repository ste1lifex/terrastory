# -*- coding: utf-8 -*-
"""汇报 act53side 各章配音的音色分布与完成情况。"""
from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUDIO = ROOT / "data" / "audio"


def main() -> None:
    dirs = sorted(p for p in AUDIO.glob("ak_activities_act53side*") if p.is_dir())
    print(f"{'章节':<12}{'句数':>6}{'时长':>9}{'音色数':>7}  主力音色")
    tot_s = tot_d = 0
    for d in dirs:
        p = d / "index.json"
        tag = d.name.replace("ak_activities_act53side_level_act53side_", "")
        if not p.is_file():
            print(f"{tag:<12}{'-':>6}{'-':>9}{'-':>7}  未生成")
            continue
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            print(f"{tag:<12}  index 损坏")
            continue
        items = j.get("items") or []
        c = collections.Counter(i.get("voice") for i in items)
        tot_s += len(items)
        tot_d += j.get("totalDur") or 0
        top = ", ".join(f"{k}({v})" for k, v in c.most_common(4))
        print(f"{tag:<12}{len(items):>6}{j.get('totalDur',0):>8.0f}s{len(c):>7}  {top}")
    print(f"\n合计 {len(dirs)} 章 / {tot_s} 句 / {tot_d/60:.1f} 分钟")
    multi = sum(1 for d in dirs if (d / "index.json").is_file() and
                len({i.get("voice") for i in json.loads(
                    (d / "index.json").read_text(encoding="utf-8")).get("items", [])}) > 1)
    print(f"多音色章节 {multi}/{len(dirs)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()