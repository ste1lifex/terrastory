# -*- coding: utf-8 -*-
"""批量重跑 act53side 剩余章节配音（多音色版）。

用法：
    python logs/redub_rest.py            # 跑未完成的
    python logs/redub_rest.py --list     # 只列计划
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

SCENES = [
    "ak_activities_act53side_level_act53side_01_beg",
    "ak_activities_act53side_level_act53side_01_end",
    "ak_activities_act53side_level_act53side_02_beg",
    "ak_activities_act53side_level_act53side_03_end",
    "ak_activities_act53side_level_act53side_04_beg",
    "ak_activities_act53side_level_act53side_04_end",
    "ak_activities_act53side_level_act53side_05_beg",
    "ak_activities_act53side_level_act53side_05_end",
    "ak_activities_act53side_level_act53side_06_beg",
    "ak_activities_act53side_level_act53side_06_end",
    "ak_activities_act53side_level_act53side_07_beg",
    "ak_activities_act53side_level_act53side_07_end",
    "ak_activities_act53side_level_act53side_09_beg",
    "ak_activities_act53side_level_act53side_09_end",
    "ak_activities_act53side_level_act53side_st01",
    "ak_activities_act53side_level_act53side_st02",
    "ak_activities_act53side_level_act53side_st03",
]
# 已经是多音色版的
DONE = {
    "ak_activities_act53side_level_act53side_08_beg",
    "ak_activities_act53side_level_act53side_08_end",
}


def is_multivoice(scene_id: str) -> bool:
    p = AUDIO / scene_id / "index.json"
    if not p.is_file():
        return False
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    return len({i.get("voice") for i in d.get("items", [])}) > 1


def main() -> None:
    todo = [s for s in SCENES if s not in DONE and not is_multivoice(s)]
    print(f"待重跑 {len(todo)} 章", flush=True)
    if "--list" in sys.argv:
        for s in todo:
            print("  ", s)
        return
    if not todo:
        print("全部已是多音色版本")
        return

    env = dict(os.environ)
    env["HF_MODULES_CACHE"] = str(ROOT / "_cache" / "hf_modules")
    env["HF_HOME"] = str(ROOT / "_cache" / "hf")
    env["PYTHONIOENCODING"] = "utf-8"

    t0 = time.time()
    ok = fail = 0
    for n, sid in enumerate(todo, 1):
        log = ROOT / "logs" / f"redub_{sid.split('_')[-1]}.log"
        print(f"\n[{n}/{len(todo)}] {sid}  {time.strftime('%H:%M:%S')}", flush=True)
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
                print(f"   ok   {len(d['items'])} 句 / {d['totalDur']:.0f}s / {vs} 个音色"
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
