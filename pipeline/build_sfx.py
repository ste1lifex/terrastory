# -*- coding: utf-8 -*-
"""把原始剧本里的音效指令补进演出数据。

背景：terra-library 的 story-media 只保留了 BGM/背景/立绘/CG，把 `PlaySound`
（音效）整类丢掉了 —— 1631 章里 0 条 sound cue。而官方 gamedata 的 `.txt`
剧本里音效有 33203 条（`[PlaySound(key="$d_avg_xxx")]`）。

做法：按「行序」把 .txt 的指令序列和 story-media 的 lines 对齐 ——
两边来自同一份脚本，台词行一一对应，所以可以用台词行做锚点，
把夹在中间的 PlaySound 插到正确的媒介行上。

产物：data/library/sfx/<sceneId>.json
    {"sceneId": ..., "cues": [{"at": <line 索引>, "key": "...", "volume": 1.0, "loop": false}]}
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config, library  # noqa: E402

STORY = ROOT / "data" / "story"
OUT = config.LIBRARY / "sfx"

ARG = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|([-\w\.\$#]+))')
CMD = re.compile(r"^\[([A-Za-z_][A-Za-z0-9_]*)(.*)\]$")
NAME = re.compile(r'^\[name="([^"]*)"\]')
SOUND = re.compile(r"^\[(PlaySound|playsound)\((.*)\)\]$", re.I)
STOPSOUND = re.compile(r"^\[(StopSound|stopsound)\((.*)\)\]$", re.I)


def parse_args(s: str) -> dict:
    return {k: (q if q else b) for k, q, b in ARG.findall(s)}


def story_path(scene_id: str) -> Path | None:
    """ak_activities_act53side_level_act53side_08_end -> activities/act53side/level_act53side_08_end.txt"""
    m = re.match(r"^ak_activities_([a-z0-9]+)_(.+)$", scene_id)
    if m:
        return STORY / "activities" / m.group(1) / f"{m.group(2)}.txt"
    m = re.match(r"^ak_obt_(.+)$", scene_id)
    if m:
        rest = m.group(1)
        # level_main_00-01_beg / memory_story_xxx_1_1 / ...
        for sub in ("main", "memory", "guide", "legion", "record", "rogue",
                    "roguelike", "rune", "sandboxperm", "tutorial"):
            if rest.startswith(sub.split("_")[0]) or True:
                p = STORY / "obt" / sub / f"{rest}.txt"
                if p.is_file():
                    return p
        for p in STORY.glob(f"obt/*/{rest}.txt"):
            return p
    return None


def norm_key(raw: str) -> str:
    """$d_avg_walk -> d_avg_walk（去掉脚本里的 $ 引用前缀）。"""
    k = (raw or "").strip()
    return k[1:] if k.startswith("$") else k


# 索引里的路径是 CDN 原始路径（audio/sound_beta_2/avg/xxx），
# 本地落盘时被归一成 audio/avg/xxx.mp3（fetch_assets 把 sound_beta_2 吃掉了）。
LOCAL_MAP = [
    ("audio/sound_beta_2/music/", "audio/music/"),
    ("audio/sound_beta_2/", "audio/"),
]


def to_local(cdn_path: str) -> str:
    """CDN 路径 -> data/assets 下的相对路径（不含扩展名）。"""
    p = cdn_path
    for a, b in LOCAL_MAP:
        if p.startswith(a):
            p = b + p[len(a):]
            break
    return p


def resolve(name: str, index: dict) -> str | None:
    """音效名字 -> 本地相对路径（不含扩展名）。"""
    n = name.lower()
    if n in index:
        return to_local(index[n])
    # 脚本里的 key 常省略前缀：rungeneral -> d_gen_rungeneral
    for pref in ("d_gen_", "d_avg_", "d_amb_", "d_"):
        if (pref + n) in index:
            return to_local(index[pref + n])
    # 退化：唯一子串命中
    hits = [v for k, v in index.items() if n in k]
    if len(hits) == 1:
        return to_local(hits[0])
    return None


def build(scene_id: str, index: dict) -> dict | None:
    sp = story_path(scene_id)
    if not sp or not sp.is_file():
        return None
    md = library.media(scene_id)
    if not md:
        return None

    lines = md.get("graph", {}).get("lines") or []
    # 演出数据里的台词行序号（只有 dialogue/choice 才算"锚点"）
    anchor_idx = []
    for i, ln in enumerate(lines):
        if ln.get("type") in ("dialogue", "choice"):
            anchor_idx.append(i)

    cues: list[dict] = []
    anchor_ptr = -1          # 当前已越过的台词锚点数
    pending: list[dict] = []  # 还没落到锚点上的音效

    for raw in sp.read_text(encoding="utf-8", errors="replace").splitlines():
        t = raw.strip()
        if not t:
            continue
        # 台词行（[name="xxx"]... 或裸文本）推进锚点
        if NAME.match(t) or (not t.startswith("[") and not t.startswith("{{")):
            anchor_ptr += 1
            at = anchor_idx[anchor_ptr] if anchor_ptr < len(anchor_idx) else (
                lines[-1].get("i", len(lines) - 1) if lines else 0)
            for p in pending:
                p["at"] = at
                cues.append(p)
            pending = []
            continue

        m = SOUND.match(t)
        if m:
            a = parse_args(m.group(2))
            key = norm_key(a.get("key") or "")
            if not key:
                continue
            path = resolve(key, index)
            pending.append({
                "key": key,
                "path": path,                       # None = 上游没有这个音效
                "volume": float(a.get("volume") or 1.0),
                "loop": (a.get("loop") or "").lower() == "true",
                "channel": a.get("channel") or "",
                "delay": float(a.get("delay") or 0.0),
            })
            continue

        ms = STOPSOUND.match(t)
        if ms:
            a = parse_args(ms.group(2))
            pending.append({
                "stop": True,
                "channel": a.get("channel") or "",
                "fadetime": float(a.get("fadetime") or 0.0),
            })

    # 尾巴上剩下的挂在最后一行
    if pending and lines:
        for p in pending:
            p["at"] = len(lines) - 1
            cues.append(p)

    return {"sceneId": scene_id, "cues": cues}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--event", default="", help="只处理某活动，如 act53side")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    idx_path = config.DATA / "assets" / "_index" / "cdn_index.json"
    index = json.loads(idx_path.read_text(encoding="utf-8"))["sound"]
    print(f"[sfx] 音效索引 {len(index)} 条", flush=True)

    OUT.mkdir(parents=True, exist_ok=True)
    cat = library.catalog()
    ids = []
    for c in cat["categories"]:
        for g in c["groups"]:
            for ch in g["chapters"]:
                sid = ch["id"]
                if args.event and f"_{args.event}_" not in sid:
                    continue
                ids.append(sid)
    if args.limit:
        ids = ids[: args.limit]
    print(f"[sfx] 待处理 {len(ids)} 章", flush=True)

    ok = skip = 0
    total_cues = miss = 0
    for i, sid in enumerate(ids, 1):
        try:
            data = build(sid, index)
        except Exception as e:  # noqa: BLE001
            print(f"  ! {sid}: {type(e).__name__}: {e}", flush=True)
            continue
        if not data or not data["cues"]:
            skip += 1
            continue
        for c in data["cues"]:
            total_cues += 1
            if c.get("path") is None and not c.get("stop"):
                miss += 1
        (OUT / f"{sid}.json").write_text(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        ok += 1
        if i % 100 == 0:
            print(f"  {i}/{len(ids)} ok={ok} skip={skip} cues={total_cues} miss={miss}",
                  flush=True)

    print(f"\n[sfx] 写出 {ok} 章 / 跳过 {skip} 章", flush=True)
    print(f"[sfx] 音效 cue {total_cues} 条，上游缺 {miss} 条"
          f"（{miss / max(total_cues, 1):.1%}）", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
