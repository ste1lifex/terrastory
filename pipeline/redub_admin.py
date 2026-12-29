# -*- coding: utf-8 -*-
"""把 NPC/旁白音色收缩到「两个管理员音色 + 佩丽卡旁白」，并只重配受影响的句子。

目标状态
--------
    旁白      -> _npc          （佩丽卡，data/voices/_npc.wav）
    男 NPC    -> end_admin_m   （管理员·男性形态中文）
    女 NPC    -> end_admin_f   （管理员·女性形态中文）
    干员本人  -> char_*        （不动）

所以 19 章里所有 `voice` 以 `end_` 开头的句子都要重配（含原来用 end_estella 的
530 句旁白），干员的句子一句都不动。

用法
----
    python pipeline/redub_admin.py --dry-run     # 只列目标句数，不加载模型、不动文件
    python pipeline/redub_admin.py               # 重写分配表 + 按章重配（可断点续跑）
    python pipeline/redub_admin.py verify        # 验收
    python pipeline/redub_admin.py cast          # 只重写 data/voices/npc_cast.json

断点续跑：某章 index.json 里已经没有 `end_*` 音色就整章跳过；中途挂掉的话
index.json 是最后才写的，因此该章仍会被认作未完成并重跑。

要求显卡全程由本脚本占用的时间约 2.5-3 小时（1500 句上下）。
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from terrastory import config, library  # noqa: E402

CHAPTER_GLOB = "data/audio/ak_activities_act53side*"
LOGDIR = ROOT / "logs"
BEFORE = LOGDIR / "redub_admin_before.json"
REPORT = LOGDIR / "redub_admin_report.json"

NARRATION = "_npc"
ADMIN_M = "end_admin_m"
ADMIN_F = "end_admin_f"
ALLOWED = {"_npc", ADMIN_M, ADMIN_F}


# ---------------------------------------------------------------- 小工具
def chapter_dirs() -> list[str]:
    out = []
    for d in sorted(glob.glob(CHAPTER_GLOB)):
        if os.path.isfile(os.path.join(d, "index.json")):
            out.append(os.path.basename(d))
    return out


def load_index(sid: str) -> dict:
    return json.loads((config.AUDIO / sid / "index.json").read_text(encoding="utf-8"))


def save_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def end_rows(sid: str) -> list[dict]:
    """这一章里 voice 以 end_ 开头、需要重配的句子。"""
    return [it for it in load_index(sid)["items"]
            if (it.get("voice") or "").startswith("end_")]


def plan() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sid in chapter_dirs():
        rows = end_rows(sid)
        if not rows:
            continue
        out[sid] = {
            "voices": sorted({it["voice"] for it in rows}),
            "rows": len(rows),
            "narration": sum(1 for it in rows if not (it.get("speaker") or "").strip()),
            "speakers": sorted({(it.get("speaker") or "") for it in rows
                                if (it.get("speaker") or "").strip()}),
        }
    return out


def snapshot(force: bool = False) -> None:
    """记下改动前的状态（verify 要用）；已存在就不覆盖，避免跑完再被覆盖。"""
    if BEFORE.is_file() and not force:
        return
    snap: dict[str, dict] = {}
    for sid in chapter_dirs():
        rows = load_index(sid)["items"]
        snap[sid] = {
            "n": len(rows),
            "voiceCounts": dict(collections.Counter(it["voice"] for it in rows)),
            "narration": {
                "n": sum(1 for it in rows if not (it.get("speaker") or "").strip()),
                "voices": dict(collections.Counter(
                    it["voice"] for it in rows if not (it.get("speaker") or "").strip())),
            },
            "items": {it["key"]: {"speaker": it.get("speaker") or "",
                                  "voice": it["voice"], "file": it.get("file"),
                                  "mtime": (os.path.getmtime(config.AUDIO / sid / it["file"])
                                            if it.get("file") else None)}
                      for it in rows},
        }
    save_json(BEFORE, snap)
    print(f"[snapshot] {len(snap)} 章 -> {BEFORE.relative_to(ROOT)}", flush=True)


def parse_log(path: Path) -> int:
    """gen_chapter 日志里的「实际重生成 N 句」。"""
    if not path.is_file():
        return 0
    done = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "实际重生成 " in line:
            try:
                done = int(line.split("实际重生成 ")[1].split(" 句")[0])
            except Exception:  # noqa: BLE001
                pass
    return done


# ---------------------------------------------------------------- cast
def rewrite_cast(dry: bool = False) -> dict[str, str]:
    """把分配表整表改成两个管理员音色：男性线索 -> end_admin_m，其余 -> end_admin_f。"""
    old = dict(library.npc_cast())
    names = set(old)
    for sid in chapter_dirs():                       # 兜底：index 里出现过的说话人
        for it in load_index(sid)["items"]:
            sp = (it.get("speaker") or "").strip()
            if sp:
                names.add(sp)
    table: dict[str, str] = {}
    for name in names:
        table[name] = ADMIN_M if library.npc_pool_kind(name) == "male" else ADMIN_F
    changed = {k: (old.get(k), v) for k, v in table.items() if old.get(k) != v}
    dist = collections.Counter(table.values())
    print(f"[cast] {len(table)} 个说话人 -> "
          f"end_admin_m {dist.get(ADMIN_M, 0)} / end_admin_f {dist.get(ADMIN_F, 0)}"
          f"（改动 {len(changed)} 条）", flush=True)
    for k, (a, b) in list(changed.items())[:6]:
        print(f"[cast]   {k:20s} {a} -> {b}", flush=True)
    if len(changed) > 6:
        print(f"[cast]   …… 其余 {len(changed) - 6} 条同类", flush=True)
    if not dry:
        library.npc_cast_replace(table)
        print(f"[cast] 写入 {library.npc_cast_path().relative_to(ROOT)}", flush=True)
    return table


def cmd_cast(args: argparse.Namespace) -> None:
    rewrite_cast(dry=args.dry_run)


# ---------------------------------------------------------------- run
def cmd_scan(args: argparse.Namespace) -> None:
    """只存改动前快照 + 列计划（不加载模型、不改音频）。"""
    snapshot(force=args.rescan)
    p = plan()
    total = sum(v["rows"] for v in p.values())
    narr = sum(v["narration"] for v in p.values())
    print(f"[scan] 待重配 {total} 句 / {len(p)} 章（旁白 {narr} 句）", flush=True)
    for sid, v in p.items():
        print(f"[scan]   {sid.replace('ak_activities_act53side_level_act53side_', ''):6s} "
              f"{v['rows']:4d} 句（旁白 {v['narration']:3d}）", flush=True)


def cmd_run(args: argparse.Namespace) -> None:
    if not library.npc_cast_path().is_file():
        print("[run] 没有分配表，先重写", flush=True)
        rewrite_cast(dry=args.dry_run)
    else:
        rewrite_cast(dry=args.dry_run)    # 幂等：确保表里没有旧音色

    p = plan()
    total = sum(v["rows"] for v in p.values())
    narr = sum(v["narration"] for v in p.values())
    print(f"\n[run] 待重配 {total} 句 / {len(p)} 章（其中旁白 {narr} 句）", flush=True)
    for sid, v in p.items():
        print(f"[run]   {sid.replace('ak_activities_act53side_level_act53side_', ''):6s} "
              f"{v['rows']:4d} 句（旁白 {v['narration']:3d}）"
              f"  旧音色 {','.join(x.replace('end_', '') for x in v['voices'])}", flush=True)
    if not p:
        print("[run] 没有需要重配的句子 —— 全部已完成", flush=True)
        return
    if args.dry_run:
        print("\n[dry-run] 只是列计划：没有加载模型、没有改任何文件", flush=True)
        return

    snapshot()
    env = dict(os.environ)
    env["HF_MODULES_CACHE"] = str(ROOT / "_cache" / "hf_modules")   # 必须是 Windows 路径
    env["HF_HOME"] = str(ROOT / "_cache" / "hf")
    env["PYTHONIOENCODING"] = "utf-8"

    LOGDIR.mkdir(exist_ok=True)
    report = json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.is_file() else {}
    chapters: dict[str, dict] = report.get("chapters") or {}
    t_all = time.time()
    done_total = 0

    for n, (sid, v) in enumerate(p.items(), 1):
        log = LOGDIR / f"redub_admin_{sid}.log"
        cmd = [str(config.PY_GLM), "-u", "-m", "terrastory.gen_chapter",
               "--scene-id", sid,
               "--only-voices", ",".join(v["voices"]),
               "--force-targets"]
        print(f"\n[run] ({n}/{len(p)}) {sid}  {v['rows']} 句 -> {log.name}", flush=True)
        t0 = time.time()
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(" ".join(cmd) + "\n")
            fh.flush()
            rc = subprocess.call(cmd, cwd=str(ROOT), env=env, stdout=fh,
                                 stderr=subprocess.STDOUT)
        dt = time.time() - t0
        done = parse_log(log)
        left = len(end_rows(sid))
        done_total += done
        chapters[sid] = {"rc": rc, "elapsed": round(dt, 1), "regenerated": done,
                         "left": left, "log": log.name,
                         "planned": v["rows"], "narration": v["narration"]}
        report["chapters"] = chapters
        report["regenerated"] = sum(c.get("regenerated") or 0 for c in chapters.values())
        save_json(REPORT, report)
        print(f"[run]   rc={rc} {dt/60:.1f} min / 重生成 {done} 句 / 残留 end_* {left} 句",
              flush=True)
        if rc != 0:
            print(f"[run]   !! 这一章失败，日志 {log}", flush=True)
        if left:
            print(f"[run]   !! 还有 {left} 句 end_* 没换掉（可能命中集不全），"
                  f"重跑本脚本会补", flush=True)

    report["elapsed"] = round(time.time() - t_all, 1)
    report["regenerated"] = sum(c.get("regenerated") or 0 for c in
                                (report.get("chapters") or {}).values())
    save_json(REPORT, report)
    print(f"\n[run] 完成：{len(p)} 章 / 重生成 {report['regenerated']} 句 / "
          f"总耗时 {report['elapsed']/60:.1f} min", flush=True)
    print("[run] 接着跑 `python pipeline/redub_admin.py verify` 验收", flush=True)


# ---------------------------------------------------------------- verify
def cmd_verify(args: argparse.Namespace) -> None:
    before = json.loads(BEFORE.read_text(encoding="utf-8")) if BEFORE.is_file() else {}
    report = json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.is_file() else {}
    ok = True

    # 验收 1：只允许 char_* / _npc / end_admin_m / end_admin_f
    bad: dict[tuple[str, str], int] = collections.Counter()
    for sid in chapter_dirs():
        for it in load_index(sid)["items"]:
            v = it.get("voice") or ""
            if v.startswith("char_") or v in ALLOWED:
                continue
            bad[(sid, v)] += 1
    print(f"[验收1] 19 章里的非法音色: {sum(bad.values())} 句"
          f" {'✅' if not bad else '❌'}")
    for (sid, v), c in sorted(bad.items()):
        print(f"         !! {sid} {v} x{c}")
    if bad:
        ok = False
    # 全站音色清单
    allv = collections.Counter()
    for sid in chapter_dirs():
        allv.update(it["voice"] for it in load_index(sid)["items"])
    print(f"  出现的音色 {len(allv)} 个: {', '.join(sorted(allv))}")

    # 验收 2：干员句数不变
    print("\n[验收2] 干员音色句数（before -> after）")
    allb = collections.Counter()
    alla = collections.Counter()
    for sid in chapter_dirs():
        allb.update(before.get(sid, {}).get("voiceCounts", {}))
        alla.update(it["voice"] for it in load_index(sid)["items"])
    for v in sorted(set(allb) | set(alla)):
        if not v.startswith("char_"):
            continue
        got, exp = alla.get(v, 0), allb.get(v, 0)
        print(f"  {v:22s} {exp:5d} -> {got:5d}{'' if got == exp else '  !! 变了'}")
        if got != exp:
            ok = False
    tot_b = sum(before.get(s, {}).get("n", 0) for s in before)
    tot_a = sum(v for v in alla.values())
    print(f"  合计句数 {tot_b} -> {tot_a}")
    if before and tot_b != tot_a:
        ok = False

    # 验收 3：旁白句数不变且全部 _npc
    print("\n[验收3] 旁白（speaker 为空）")
    nb = sum(before.get(s, {}).get("narration", {}).get("n", 0) for s in before) or None
    rows = [(sid, it) for sid in chapter_dirs() for it in load_index(sid)["items"]
            if not (it.get("speaker") or "").strip()]
    na = len(rows)
    nv = collections.Counter(it["voice"] for _s, it in rows)
    print(f"  句数 {nb if nb is not None else '?'} -> {na}   音色 {dict(nv)}")
    if nb is not None and na != nb:
        ok = False
    if set(nv) - {NARRATION}:
        ok = False
        print(f"  !! 旁白里还有非 {NARRATION} 的音色")

    # 验收 4：重配量 / 耗时 / 每章音色数
    print("\n[验收4] 重配量与耗时")
    ch = report.get("chapters") or {}
    planned = sum((c.get("planned") or c.get("regenerated") or 0) for c in ch.values())
    print(f"  计划 {planned} 句 / 重生成 {report.get('regenerated', '?')} 句 / "
          f"总耗时 {(report.get('elapsed') or 0)/60:.1f} min / {len(ch)} 章")
    for sid, c in ch.items():
        tail = f"  残留 {c['left']}" if c.get("left") else ""
        print(f"    {sid.replace('ak_activities_act53side_level_act53side_', ''):6s} "
              f"{c['regenerated']:4d} 句 {c['elapsed']/60:5.1f} min  rc={c['rc']}{tail}")
    print("\n  每章音色数（before -> after）")
    for sid in chapter_dirs():
        b = len(before.get(sid, {}).get("voiceCounts", {}))
        a = len({it["voice"] for it in load_index(sid)["items"]})
        print(f"    {sid.replace('ak_activities_act53side_level_act53side_', ''):6s} "
              f"{b:2d} -> {a:2d}   {sorted({it['voice'] for it in load_index(sid)['items']})}")

    # 验收 5：抽查 2 句
    print("\n[验收5] 抽查（voice 变了 + wav mtime 变新）")
    moved = []
    for sid in chapter_dirs():
        for it in load_index(sid)["items"]:
            b = before.get(sid, {}).get("items", {}).get(it["key"])
            if b and b["voice"] != it["voice"]:
                moved.append((sid, it, b))
    print(f"  voice 变化 {len(moved)} 句")
    picked, seen = [], set()
    for sid, it, b in moved:
        if b["voice"] in seen and len(picked) < 2:
            continue
        picked.append((sid, it, b))
        seen.add(b["voice"])
        if len(picked) >= 2:
            break
    for sid, it, b in picked:
        wav = config.AUDIO / sid / (it.get("file") or "")
        mt = os.path.getmtime(wav) if wav.is_file() else None
        fresh = mt is not None and b.get("mtime") is not None and mt > b["mtime"] + 1
        print(f"  {sid.replace('ak_activities_act53side_level_act53side_', '')}"
              f"  {it['key']}")
        print(f"    说话人 {(it.get('speaker') or '(旁白)')}  {b['voice']} -> {it['voice']}")
        print(f"    文本   {(it.get('text') or '')[:26]}")
        print(f"    wav    {time.ctime(b['mtime'])} -> {time.ctime(mt)}"
              f"  {'新' if fresh else '!! 没变新'}")
        if not fresh:
            ok = False

    print(f"\n[verify] {'全部通过 ✅' if ok else '有问题 ❌'}")
    if not ok:
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", default="run",
                    choices=["run", "cast", "verify", "scan"],
                    help="默认 run（重写分配表 + 重配）")
    ap.add_argument("--rescan", action="store_true",
                    help="scan 时强制重拍改动前快照")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不动文件/不加载模型")
    args = ap.parse_args(argv)
    {"run": cmd_run, "cast": cmd_cast, "verify": cmd_verify,
     "scan": cmd_scan}[args.action](args)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
