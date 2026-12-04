# -*- coding: utf-8 -*-
"""统计夏活（act53side）涉及的配音角色：干员 / NPC / 非角色，并推断性别。"""
from __future__ import annotations

import collections
import glob
import json
import os
import sys

import numpy as np
import soundfile as sf

sys.path.insert(0, os.getcwd())
from terrastory import library as L  # noqa: E402

VOICES = "data/voices"

# 明确性别线索
MALE_HINT = ("父亲", "先生", "男声", "男性", "小子", "少年", "叔叔", "大爷", "老头", "兄弟")
FEMALE_HINT = ("母亲", "夫人", "少女", "女孩", "女声", "女性", "姐姐", "阿姨", "女士", "老板娘")
# 称谓/职能型临时 NPC（不是有名字的剧情角色）
ROLE_HINT = ("村民", "矿工", "职员", "维修员", "联络员", "负责人", "干员", "保镖",
             "路人", "老人", "感染者", "司机", "文员", "前台", "店长", "主管",
             "年轻人", "人们", "员工", "球员", "记者", "管家", "医疗人员",
             "手下", "声音", "广播", "快讯", "回响", "喊声", "哭喊", "宣布声",
             "接线员", "塔台", "物资箱", "鼷兽", "妇人", "男子", "女子")


def f0(path: str) -> float:
    try:
        y, sr = sf.read(path, dtype="float32")
    except Exception:
        return 0.0
    if getattr(y, "ndim", 1) > 1:
        y = y.mean(1)
    y = y - y.mean()
    if len(y) < sr // 10:
        return 0.0
    w = int(0.04 * sr)
    vals = []
    for s in range(0, len(y) - w, w * 2):
        seg = y[s:s + w]
        if np.abs(seg).mean() < 2e-3:
            continue
        c = np.correlate(seg, seg, "full")[w - 1:]
        lo, hi = int(sr / 400), int(sr / 70)
        if hi >= len(c):
            continue
        i = lo + int(np.argmax(c[lo:hi]))
        if i:
            vals.append(sr / i)
    return float(np.median(vals)) if vals else 0.0


def main() -> None:
    scenes = [os.path.basename(p)[:-5]
              for p in glob.glob("data/library/scene/*act53side*.json")]
    spk = collections.Counter()
    per: dict[str, set] = {}
    for sid in scenes:
        try:
            c = L.build_cast(sid)
        except Exception:
            continue
        for it in c["items"]:
            s = (it.get("speaker") or "").strip()
            spk[s] += 1
            per.setdefault(s, set()).add(it.get("voice"))

    total_lines = sum(spk.values())
    narration = spk.get("", 0)
    choice = spk.get("选择", 0)
    composite = [s for s in spk if ("&" in s or "＆" in s)]

    oper, npc = [], []
    for s in spk:
        if not s or s == "选择" or s in composite:
            continue
        (oper if any(v.startswith("char_") for v in per[s]) else npc).append(s)

    # 干员性别：用参考音色基频
    op_gender = {}
    for s in oper:
        v = sorted(per[s])[0]
        p = os.path.join(VOICES, v + ".wav")
        f = f0(p)
        op_gender[s] = ("男" if 0 < f < 165 else "女" if f >= 165 else "?"), f

    # NPC 分类与性别
    core, role_, unknown_g = [], [], []
    for s in npc:
        g = "男" if any(k in s for k in MALE_HINT) else "女" if any(k in s for k in FEMALE_HINT) else "?"
        rec = (s, spk[s], g)
        if any(k in s for k in ROLE_HINT):
            role_.append(rec)
        else:
            core.append(rec)

    print(f"章节 {len(scenes)} · 台词 {total_lines} 句 · 说话人标签 {len(spk)} 个")
    print(f"  旁白(空说话人) {narration} 句 · 选项 {choice} 句")
    print(f"  多人合说  {len(composite)} 个标签: {', '.join(composite)}")
    print()
    print(f"■ 干员（有专属音色）{len(oper)} 人")
    mc = collections.Counter(g for g, _ in op_gender.values())
    print(f"   男 {mc['男']} / 女 {mc['女']} / 未定 {mc['?']}")
    for s in sorted(oper, key=lambda x: -spk[x]):
        g, f = op_gender[s]
        print(f"     {spk[s]:5d}  {s:<14s} {sorted(per[s])[0]:<20s} {g} ({f:.0f}Hz)")
    print()
    print(f"■ 有名字的核心 NPC {len(core)} 人（外请/需要一个独立音色）")
    for s, n, g in sorted(core, key=lambda x: -x[1]):
        print(f"     {n:5d}  {s:<16s} 性别{g}")
    print()
    print(f"■ 职能/群体型临时 NPC {len(role_)} 个标签（可用同一批通用音色覆盖）")
    for s, n, g in sorted(role_, key=lambda x: -x[1]):
        print(f"     {n:5d}  {s:<16s} 性别{g}")
    print()
    gc = collections.Counter(g for _, _, g in core)
    gr = collections.Counter(g for _, _, g in role_)
    print("=== 汇总 ===")
    print(f"干员   {len(oper):3d} 人   男{mc['男']:2d} 女{mc['女']:2d} 未定{mc['?']:2d}")
    print(f"核心NPC {len(core):3d} 人   男{gc['男']:2d} 女{gc['女']:2d} 未定{gc['?']:2d}")
    print(f"临时NPC {len(role_):3d} 个   男{gr['男']:2d} 女{gr['女']:2d} 未定{gr['?']:2d}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
