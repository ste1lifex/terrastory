# -*- coding: utf-8 -*-
"""夏活 act53side 全量重配（新音色池：终末地 NPC/旁白 + 干员本人）。

用法：
    python pipeline/redub_act53side.py            # 全部 19 章
    python pipeline/redub_act53side.py --list     # 只列计划
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUDIO = ROOT / "data" / "audio"
PY = Path(r"F:\commuting\envs\glm\Scripts\python.exe")


def scenes() -> list[str]:
    return sorted(p.name for p in AUDIO.iterdir()
                  if p.is_dir() and p.name.startswith("ak_activities_act53side")
                  and (p / "index.json").is_file())


def main() -> None:
    ids = scenes()
    print(f"待重配 {len(ids)} 章", flush=True)
    if "--list" in sys.argv:
        for s in ids:
            print("  ", s)
        return

    env = dict(os.environ)
    env["HF_MODULES_CACHE"] = str(ROOT / "_cache" / "hf_modules")
    env["HF_HOME"] = str(ROOT / "_cache" / "hf")
    env["PYTHONIOENCODING"] = "utf-8"

    t0 = time.time()
    ok = fail = 0
    for n, sid in enumerate(ids, 1):
        log = ROOT / "logs" / f"rev_{sid.split('act53side_')[-1]}.log"
        print(f"\n[{n}/{len(ids)}] {sid}  {time.strftime('%H:%M:%S')}", flush=True)
        with open(log, "w", encoding="utf-8") as fh:
            rc = subprocess.call(
                [str(PY), "-u", "-m", "terrastory.gen_chapter",
                 "--scene-id", sid, "--force"],
                cwd=str(ROOT), env=env, stdout=fh, stderr=subprocess.STDOUT)
        if rc == 0:
            ok += 1
            try:
                d = json.loads((AUDIO / sid / "index.json").read_text(encoding="utf-8"))
                vs = len({i.get("voice") for i in d.get("items", [])})
                print(f"   ok  {len(d['items'])} 句 / {d['totalDur']:.0f}s / {vs} 音色"
                      f" / 累计 {(time.time()-t0)/3600:.2f}h", flush=True)
            except Exception:
                print("   ok (index 读取失败)", flush=True)
        else:
            fail += 1
            print(f"   FAIL rc={rc} 见 {log.name}", flush=True)
    print(f"\n完成：ok={ok} fail={fail} 用时 {(time.time()-t0)/3600:.2f}h", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
