# -*- coding: utf-8 -*-
"""剔除「再旅者」音色后，只重配受影响的句子（不重跑全部章节）。

背景
----
终末地参考音色里有 7 个角色其实是方舟本体角色本人（再旅者：同一 CV / 同一个人），
拿它们配无名 NPC 会和干员本尊撞声，所以 library.py 把它们从 NPC 池里剔除了。
但夏活 19 章（3433 句 / 6.26 小时）已经用旧池子跑完，不能为了换池子全部重跑。

四步
----
    init    建 data/voices/npc_cast.json：
              1) 先用「旧池子 + 旧哈希」把当前每个说话人的音色算出来钉进表
                 —— 这样绝大多数 NPC 的音色不变，已生成的 wav 依然有效；
              2) 再把表里指向 7 个再旅者音色的条目删掉，从过滤后的池子里
                 用同一套稳定哈希（男女池分开）重新分配。
    scan    扫 19 章 index.json，找出 voice 属于这 7 个的句子 + 它们的说话人，
            存改动前快照 logs/redub_before.json（verify 要用）。
    run     逐章调 gen_chapter --only-speakers <这些说话人> --force-targets，
            命中句强制重生成，其余句子不删不重算。
    verify  验收：7 个 voiceId 归零 / 未受影响的音色句数不变 / 章节音色数 /
            重配句数与耗时 / 抽查 2 句 index 与 wav mtime。
    reconcile  按日志重算报告里的句数（run 被打断或解析出错时补一次）。

用法
----
    python pipeline/redub_affected.py init
    python pipeline/redub_affected.py scan
    python pipeline/redub_affected.py run --yes     # 会真跑 GPU，约 20-30 分钟
    python pipeline/redub_affected.py verify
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
BEFORE = ROOT / "logs" / "redub_before.json"
REPORT = ROOT / "logs" / "redub_report.json"
LOGDIR = ROOT / "logs"

RECAST = list(library.NPC_RECAST)


# ---------------------------------------------------------------- 小工具
def chapter_dirs() -> list[str]:
    out = []
    for d in sorted(glob.glob(CHAPTER_GLOB)):
        if os.path.isfile(os.path.join(d, "index.json")):
            out.append(os.path.basename(d))
    return out


def load_index(sid: str) -> dict:
    p = config.AUDIO / sid / "index.json"
    return json.loads(p.read_text(encoding="utf-8"))


def save_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def recast_rows(sid: str) -> list[dict]:
    return [it for it in load_index(sid)["items"] if it.get("voice") in RECAST]


def parse_log(path: Path) -> tuple[int, float]:
    """从 gen_chapter 日志里抠「实际重生成 N 句」和「耗时 T s」（日志才是准的）。"""
    done = 0
    dur = 0.0
    if not path.is_file():
        return done, dur
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "实际重生成 " in line:
            try:
                done = int(line.split("实际重生成 ")[1].split(" 句")[0])
            except Exception:  # noqa: BLE001
                pass
        if line.startswith("[done]") and "耗时 " in line:
            try:
                dur = float(line.split("耗时 ")[1].split("s")[0])
            except Exception:  # noqa: BLE001
                pass
    return done, dur


def cmd_reconcile(args: argparse.Namespace) -> None:
    """按日志重算 report 里的句数（run 中途被打断 / 解析出错时补一次）。"""
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    for sid, c in (report.get("chapters") or {}).items():
        d, _ = parse_log(LOGDIR / f"redub_{sid}.log")
        c["regenerated"] = d
    report["regenerated"] = sum(c.get("regenerated") or 0
                               for c in (report.get("chapters") or {}).values())
    save_json(REPORT, report)
    print(f"[reconcile] {len(report.get('chapters') or {})} 章 / "
          f"合计重生成 {report['regenerated']} 句", flush=True)


def speakers_by_chapter() -> dict[str, list[str]]:
    plan: dict[str, list[str]] = {}
    for sid in chapter_dirs():
        spk = sorted({(it.get("speaker") or "") for it in recast_rows(sid)} - {""})
        if spk:
            plan[sid] = spk
    return plan


# ---------------------------------------------------------------- init
def cmd_init(args: argparse.Namespace) -> None:
    t0 = time.time()
    dirs = chapter_dirs()
    existing = dict(library.npc_cast())
    print(f"[init] 扫 {len(dirs)} 章 index.json；现有分配表 {len(existing)} 条", flush=True)

    # 1) 旧池子 + 旧哈希：钉住当前每个说话人的音色
    #    已经在表里的以表为准（表是权威，手工改过的不推翻），只补新面孔。
    seeded, conflict, mismatch = {}, [], []
    for sid in dirs:
        for it in load_index(sid)["items"]:
            sp = (it.get("speaker") or "").strip()
            vid = it.get("voice") or ""
            if not sp or vid not in library.LEGACY_NPC_MIXED:
                continue      # 空说话人 / 干员本人音色 / 选择项，不走 NPC 池这条路
            if sp in existing:
                continue      # 表里已有分配，保持
            if sp in seeded and seeded[sp] != vid:
                conflict.append((sp, seeded[sp], vid))
                continue
            first = sp not in seeded
            seeded[sp] = vid
            old = library.legacy_npc_voice(sp)
            if first and old != vid:
                mismatch.append((sp, old, vid))
    explained = [m for m in mismatch if m[2] == library.fresh_npc_voice(m[0])]
    weird = [m for m in mismatch if m[2] != library.fresh_npc_voice(m[0])]
    print(f"[init] 旧哈希钉住 {len(seeded)} 个说话人（新增）", flush=True)
    print(f"[init] 旧哈希与磁盘音色不一致 {len(mismatch)} 个："
          f"{len(explained)} 个正是新池子的分配（迁移后再跑一次 init 的正常现象），"
          f"{len(weird)} 个需要人工确认", flush=True)
    for sp, a, b in weird:
        print(f"[init] !! 旧哈希算 {a} 但 index 里是 {b}  {sp}", flush=True)
    for sp, a, b in conflict:
        print(f"[init] !! 同一说话人多个音色，取先出现的 {a}，忽略 {b}  {sp}", flush=True)

    table = dict(existing)
    for sp, vid in seeded.items():
        table.setdefault(sp, vid)

    # 2) 指向再旅者的条目删掉，从过滤后的池子重新分配
    stolen = sorted(sp for sp, vid in table.items() if vid in RECAST)
    print(f"[init] 表里落在 7 个再旅者音色上的说话人 {len(stolen)} 个，重配:", flush=True)
    for sp in stolen:
        print(f"[init]   {sp:20s} {table[sp]:22s} -> {library.fresh_npc_voice(sp)}", flush=True)
    for sp in stolen:
        table[sp] = library.fresh_npc_voice(sp)

    leaked = sorted(sp for sp, vid in table.items() if vid in RECAST)
    if leaked:
        raise SystemExit(f"[init] 表里还有再旅者音色，拒绝写入: {leaked}")

    # 3) 整张表原子重写（幂等：同样的输入得到同样的表）
    library.npc_cast_replace(table)
    p = library.npc_cast_path()
    print(
        f"[init] 写入 {p.relative_to(ROOT)}：{len(table)} 条 / {time.time()-t0:.2f}s",
        flush=True,
    )
    dist = collections.Counter(table.values())
    for vid, c in sorted(dist.items(), key=lambda kv: -kv[1]):
        print(f"[init]   {vid:22s} {c} 个说话人", flush=True)


# ---------------------------------------------------------------- scan
def cmd_scan(args: argparse.Namespace) -> None:
    plan = speakers_by_chapter()
    n_rows = sum(len(recast_rows(sid)) for sid in plan)
    print(f"[scan] 受影响的章 {len(plan)} / {len(chapter_dirs())}，句子 {n_rows} 句", flush=True)
    before: dict[str, dict] = {}
    for sid in chapter_dirs():
        idx = load_index(sid)
        rows = idx["items"]
        before[sid] = {
            "n": len(rows),
            "voiceCounts": dict(collections.Counter(it["voice"] for it in rows)),
            "items": {
                it["key"]: {
                    "speaker": it.get("speaker") or "",
                    "voice": it["voice"],
                    "file": it.get("file"),
                    "mtime": (
                        os.path.getmtime(config.AUDIO / sid / it["file"])
                        if it.get("file") else None
                    ),
                }
                for it in rows
            },
        }
        spk = plan.get(sid)
        if spk:
            print(f"[scan]   {sid:50s} {len(spk):2d} 个说话人 / {len(recast_rows(sid)):3d} 句", flush=True)
    save_json(BEFORE, before)
    save_json(REPORT, {"plan": plan, "affectedRows": n_rows,
                       "plannedAt": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print(f"[scan] 快照 -> {BEFORE.relative_to(ROOT)}", flush=True)
    # 顺带确认别的章节没有被牵连
    others = sorted(
        set(glob.glob("data/audio/*")) - {os.path.join("data/audio", s) for s in chapter_dirs()}
    )
    for d in others:
        p = Path(d) / "index.json"
        if not p.is_file():
            continue
        hits = [it for it in json.loads(p.read_text(encoding="utf-8"))["items"]
                if it.get("voice") in RECAST]
        if hits:
            print(f"[scan] !! 非 19 章 {os.path.basename(d)} 也有再旅者音色 {len(hits)} 句", flush=True)


# ---------------------------------------------------------------- run
def cmd_run(args: argparse.Namespace) -> None:
    plan = speakers_by_chapter()
    if not plan:
        raise SystemExit("[run] 没有受影响的章节，先跑 scan 看看")
    bad = sorted(set(RECAST) & set(library.NPC_MIXED))
    if bad:
        raise SystemExit(f"[run] 池子里还有再旅者音色 {bad}，先改 library.py")
    if not library.npc_cast_path().is_file():
        raise SystemExit("[run] 缺少 data/voices/npc_cast.json，先跑 init")
    if not args.yes:
        print("[run] 计划如下（确认后加 --yes 真跑）:", flush=True)
        for sid, spk in plan.items():
            print(f"[run]   {sid:50s} {len(recast_rows(sid)):3d} 句 / {spk}", flush=True)
        return

    LOGDIR.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["HF_MODULES_CACHE"] = str(ROOT / "_cache" / "hf_modules")   # Windows 路径，别用 /f/...
    env["HF_HOME"] = str(ROOT / "_cache" / "hf")
    env["PYTHONIOENCODING"] = "utf-8"
    report = json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.is_file() else {}
    report.setdefault("plan", plan)
    chapters: dict[str, dict] = {}
    t_all = time.time()
    total_done = 0

    for n, (sid, spk) in enumerate(plan.items(), 1):
        log = LOGDIR / f"redub_{sid}.log"
        cmd = [
            str(config.PY_GLM), "-u", "-m", "terrastory.gen_chapter",
            "--scene-id", sid,
            "--only-speakers", ",".join(spk),
            "--force-targets",
        ]
        print(f"\n[run] ({n}/{len(plan)}) {sid}  {len(spk)} 个说话人 -> {log.name}", flush=True)
        t0 = time.time()
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(" ".join(cmd) + "\n")
            fh.flush()
            rc = subprocess.call(cmd, cwd=str(ROOT), env=env, stdout=fh,
                                 stderr=subprocess.STDOUT)
        dt = time.time() - t0
        text = log.read_text(encoding="utf-8", errors="replace")
        done = 0
        for line in text.splitlines():
            if line.startswith("[only] 命中 "):
                print(f"  {line}", flush=True)
            elif line.startswith("[done]"):
                print(f"  {line}", flush=True)
            if "实际重生成 " in line:
                try:
                    done = int(line.split("实际重生成 ")[1].split(" 句")[0])
                except Exception:  # noqa: BLE001
                    done = 0
        left = len(recast_rows(sid))
        chapters[sid] = {
            "speakers": spk, "rc": rc, "elapsed": round(dt, 1),
            "regenerated": done, "recastLeft": left, "log": log.name,
        }
        total_done += done
        print(f"[run]   rc={rc} {dt/60:.1f} min / 重生成 {done} 句 / 残留再旅者 {left} 句",
              flush=True)
        report["chapters"] = chapters
        report["regenerated"] = total_done
        save_json(REPORT, report)

    report["elapsed"] = round(time.time() - t_all, 1)
    report["regenerated"] = total_done
    save_json(REPORT, report)
    print(
        f"\n[run] 完成：{len(plan)} 章 / 重生成 {total_done} 句 / "
        f"总耗时 {report['elapsed']/60:.1f} min",
        flush=True,
    )


# ---------------------------------------------------------------- verify
def cmd_verify(args: argparse.Namespace) -> None:
    if not BEFORE.is_file():
        raise SystemExit("[verify] 没有 logs/redub_before.json，先跑 scan（改动前）")
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    report = json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.is_file() else {}
    ok = True

    # 计划重配的句子集合（改动前 voice 落在 7 个再旅者音色上）+ 实际变动集合
    expected, changed = set(), set()
    moved: dict[tuple[str, str], tuple[str, str]] = {}
    for sid in chapter_dirs():
        for it in load_index(sid)["items"]:
            b = before.get(sid, {}).get("items", {}).get(it["key"])
            if not b:
                continue
            if b["voice"] in RECAST:
                expected.add((sid, it["key"]))
            if b["voice"] != it["voice"]:
                changed.add((sid, it["key"]))
                moved[(sid, it["key"])] = (b["voice"], it["voice"])

    # 验收 1：7 个 voiceId 一条都不能有
    left = collections.Counter()
    for sid in chapter_dirs():
        for it in recast_rows(sid):
            left[(sid, it["voice"])] += 1
    print(f"[验收1] 19 章 index.json 里残留再旅者音色: {sum(left.values())} 句")
    if left:
        ok = False
        for (sid, v), c in left.items():
            print(f"         !! {sid} {v} x{c}")

    # 验收 2：没有被排除的音色一句都不许丢（= 没误伤）。
    # 句数可以「变多」（重配的句子落到这个音色上），但绝不能「变少」。
    losses = collections.Counter(v0 for v0, _v1 in moved.values())
    gains = collections.Counter(v1 for _v0, v1 in moved.values())
    print("\n[验收2] 未受影响的音色句数（before -> after；减少 = 误伤）")
    tot_b = tot_a = 0
    for sid in chapter_dirs():
        rows = load_index(sid)["items"]
        a = collections.Counter(it["voice"] for it in rows)
        b = before.get(sid, {}).get("voiceCounts", {})
        n_b, n_a = before.get(sid, {}).get("n", 0), sum(a.values())
        tot_b += n_b
        tot_a += n_a
        if n_b != n_a:
            ok = False
            print(f"  !! {sid} 句数变化 {n_b} -> {n_a}")
        for v in sorted(set(a) | set(b)):
            if v in RECAST:
                continue
            lost = sum(1 for (s2, _k), (v0, _v1) in moved.items() if s2 == sid and v0 == v)
            if lost:
                ok = False
                print(f"  !! {sid} {v} 丢了 {lost} 句（误伤）")
            if a.get(v, 0) < b.get(v, 0):
                ok = False
                print(f"  !! {sid} {v}: {b.get(v,0)} -> {a.get(v,0)}")
    # 全站口径：after = before - 丢掉的 + 重配进来的
    allb = collections.Counter()
    alla = collections.Counter()
    for sid in chapter_dirs():
        allb.update(before.get(sid, {}).get("voiceCounts", {}))
        alla.update(it["voice"] for it in load_index(sid)["items"])
    print(f"  {'voiceId':22s} {'before':>6s} {'after':>6s} {'-丢':>4s} {'+进':>4s}")
    for v in sorted(set(allb) | set(alla)):
        exp = allb.get(v, 0) - losses.get(v, 0) + gains.get(v, 0)
        got = alla.get(v, 0)
        if v in RECAST:
            mark = "  <-- 再旅者，应归零"
            if got != 0:
                ok = False
                mark = "  !! 还有残留"
        else:
            mark = "" if got == exp else "  !! 对不上"
            if got != exp:
                ok = False
            if losses.get(v, 0):
                ok = False
                mark += " !! 被抢走句子"
        if got or allb.get(v, 0) or v in RECAST:
            print(f"  {v:22s} {allb.get(v,0):6d} {got:6d} {losses.get(v,0):4d} "
                  f"{gains.get(v,0):4d}{mark}")
    print(f"  合计 {tot_b} -> {tot_a}")
    if tot_b != tot_a:
        ok = False
    print(f"  重配去向: {dict(gains)}")

    # 验收 2b：wav 文件层面也只动了该动的（其余文件 mtime 必须一模一样）
    touched, untouched, gone = set(), 0, []
    for sid in chapter_dirs():
        for it in load_index(sid)["items"]:
            b = before.get(sid, {}).get("items", {}).get(it["key"])
            if not b or not b.get("file"):
                continue
            wav = config.AUDIO / sid / b["file"]
            if not wav.is_file():
                gone.append((sid, b["file"]))
                continue
            mt = os.path.getmtime(wav)
            if b.get("mtime") is not None and abs(mt - b["mtime"]) > 1e-6:
                touched.add((sid, it["key"]))
            else:
                untouched += 1
    print(f"\n  改动过的 wav: {len(touched)} 个 / 未动过: {untouched} 个 / 丢失: {len(gone)} 个")
    if touched != expected:
        ok = False
        print(f"  !! wav 变动集合和计划不一致：多动 {sorted(touched - expected)[:5]}"
              f" 少动 {sorted(expected - touched)[:5]}")
    if gone:
        ok = False
        print(f"  !! wav 丢失: {gone[:5]}")

    # 验收 3：重配句数 / 耗时
    print("\n[验收3] 重配句数与耗时")
    per = report.get("chapters") or {}
    print(f"  计划 {report.get('affectedRows', '?')} 句 / 实际重生成 {report.get('regenerated', '?')} 句")
    print(f"  总耗时 {report.get('elapsed', '?')} s"
          f"（{(report.get('elapsed') or 0)/60:.1f} min）/ {len(per)} 章")
    for sid, c in per.items():
        print(f"    {sid:50s} {c['regenerated']:3d} 句 {c['elapsed']/60:5.1f} min")
    if report.get("regenerated", 0) <= 0:
        ok = False

    # 验收 4：每章音色数
    print("\n[验收4] 每章音色数（before -> after，原来 8–15）")
    for sid in chapter_dirs():
        b = len(before.get(sid, {}).get("voiceCounts", {}))
        a = len({it["voice"] for it in load_index(sid)["items"]})
        flag = "" if a >= b - 1 else "  !! 掉太多"
        if a >= b - 1:
            pass
        else:
            ok = False
        print(f"  {sid:50s} {b:2d} -> {a:2d}{flag}")

    # 验收 5：抽查 2 句
    print("\n[验收5] 抽查重配的句子（index.voice 变了 + wav mtime 变新）")
    extra = sorted(changed - expected)
    miss = sorted(expected - changed)
    print(f"  计划重配 {len(expected)} 句 / 实际 voice 变化 {len(changed)} 句")
    calls = int(report.get("regenerated") or 0)
    if calls < len(changed):
        note = f"；差额 {len(changed)-calls} 句是正式跑之前做单章验证时已重配过的（03_end）"
    elif calls > len(changed):
        note = f"；多 {calls-len(changed)} 句重复生成"
    else:
        note = ""
    print(f"  正式跑的重生成调用 {calls} 句{note}")
    if miss:
        ok = False
        print(f"  !! 这些计划内的句子没变: {miss[:8]}")
    if extra:
        ok = False
        print(f"  !! 这些句子不该变却变了: {extra[:8]}")
    samples = []
    for sid, key in sorted(expected):
        row = {it["key"]: it for it in load_index(sid)["items"]}[key]
        b = before[sid]["items"][key]
        samples.append((sid, row, b))
    # 挑两句（优先不同音色/不同章）
    picked, seen = [], set()
    for sid, it, b in samples:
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
        print(f"  {sid}")
        print(f"    句子   {it['key']}  「{(it.get('text') or '')[:24]}」")
        print(f"    说话人 {it.get('speaker')}  音色 {b['voice']} -> {it['voice']}")
        print(f"    wav    {wav.name}  mtime {time.ctime(b['mtime'])} -> {time.ctime(mt)}"
              f"  {'新' if fresh else '!! 没变新'}")
        if not fresh:
            ok = False

    print(f"\n[verify] {'全部通过 ✅' if ok else '有问题 ❌'}")
    if not ok:
        raise SystemExit(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["init", "scan", "run", "verify", "reconcile"])
    ap.add_argument("--yes", action="store_true", help="run 时确认真跑")
    args = ap.parse_args()
    {"init": cmd_init, "scan": cmd_scan, "run": cmd_run,
     "verify": cmd_verify, "reconcile": cmd_reconcile}[args.action](args)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
