# -*- coding: utf-8 -*-
"""改完 tn.py 后，只重做 TN 文本变化的句子（--restale）。"""
from __future__ import annotations
import json, os, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
AUDIO = ROOT / "data" / "audio"
PY_ = Path(r"F:\commuting\envs\glm\Scripts\python.exe")

def main() -> None:
    ids = sorted(p.name for p in AUDIO.iterdir()
                 if p.is_dir() and p.name.startswith("ak_activities_act53side")
                 and (p / "index.json").is_file())
    env = dict(os.environ)
    env.update(HF_MODULES_CACHE=str(ROOT / "_cache" / "hf_modules"),
               HF_HOME=str(ROOT / "_cache" / "hf"), PYTHONIOENCODING="utf-8")
    t0 = time.time(); ok = fail = 0
    for n, sid in enumerate(ids, 1):
        log = ROOT / "logs" / f"stale_{sid.split('act53side_')[-1]}.log"
        print(f"[{n}/{len(ids)}] {sid}  {time.strftime('%H:%M:%S')}", flush=True)
        with open(log, "w", encoding="utf-8") as fh:
            rc = subprocess.call([str(PY_), "-u", "-m", "terrastory.gen_chapter",
                                  "--scene-id", sid, "--restale"],
                                 cwd=str(ROOT), env=env, stdout=fh, stderr=subprocess.STDOUT)
        if rc == 0:
            ok += 1
            tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
            print("   ok " + (tail[0][:100] if tail else ""), flush=True)
        else:
            fail += 1; print(f"   FAIL rc={rc}", flush=True)
    print(f"\n完成 ok={ok} fail={fail} 用时 {(time.time()-t0)/60:.1f} min", flush=True)

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
