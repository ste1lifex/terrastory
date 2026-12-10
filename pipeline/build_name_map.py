# -*- coding: utf-8 -*-
"""从全量剧情统计「说话人名 -> 干员 charId」映射。

为什么需要：剧情里同一角色会用多个立绘 id 出场，其中有些是 `avg_npc_*`
（无名 NPC 素材），但剧本给的名字是有名有姓的角色。如果只按立绘 id 查音色，
这些句子会掉进佩丽卡兜底，和有配音的角色混在一起。

做法：扫全部演出数据，对每条有 speakerArt 的台词记 (spk_zh, 立绘推得的 charId)，
按出现次数投票，取每名字的主力 charId。只保留能在 data/voices 里找到参考音频的。

产物：data/voices/name_map.json  {"塔妮": {"charId": "char_4235_thumpy", "n": 480}}
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config  # noqa: E402

AVG = re.compile(r"^avg_(\d+_[a-z0-9]+?)(?:_\d+)?$")
FORM = re.compile(r"^(char_\d+_[a-z0-9]+?)_\d+$")

# 泛称/占位别建映射：这些名字在不同章节指不同人，硬映射只会更糟
GENERIC = re.compile(
    r"^(\?{2,}|？+|…+|—+|\*+|旁白|众人|所有人|某人|有人|对方|声音|神秘的?声音|"
    r"男性|女性|男子|女子|少年|少女|老人|孩子|孩童|村民|士兵|干员|研究员|医生|"
    r"整合运动成员|整合运动|乌萨斯军警|罗德岛干员|感染者|难民|商人|工人|矿工)$"
)

# 物件/媒介类「说话人」：剧本里让收音机、广播、屏幕「说话」，
# 而 terra 的 speakerArt 记的是那一帧屏幕上的立绘 —— 于是「收音机」
# 会被投票成某个干员（实测：收音机 → 缄默德克萨斯 3/3）。
# 这类名字不是人，不能进映射表。
OBJECT = re.compile(
    r"(收音机|广播|电视|屏幕|荧幕|扬声器|喇叭|对讲机|通讯器|录音|录像|播报|"
    r"新闻|快讯|系统|机械音|电子音|合成音|警报|提示音|电话里|电话中|"
    r"音箱|大屏幕|喇叭里|广播里|通讯里)$"
)

# 多人合说：「陈&梁洵&左乐」是三个人一起说话，投票只会落到其中一个人的立绘上，
# 拿它当这个人的常用名是错的。
COMPOSITE = re.compile(r"[&＆+＋/／、]|(?:和|与|跟)[^的]{1,6}$")
# 至少要占该名字出现次数的一半，才认为映射可信
MIN_SHARE = 0.5


NPC_ART = re.compile(r"^avg_npc_")

# 无名 NPC 立绘在票箱里的占位键：必须计入分母，否则「少数干员票」会被放大成 100%
NPC_KEY = "\0npc"


def sprite_to_char(art: str) -> str:
    """立绘 id -> 候选键。

    返回 charId 表示「干员立绘」；返回 NPC_KEY 表示「无名 NPC 立绘」；
    空串表示无法判定（不投票）。
    """
    a = (art or "").strip().lower()
    if not a:
        return ""
    base = a.split("#")[0].split("$")[0]
    if NPC_ART.match(base):
        return NPC_KEY
    if base.startswith("char_"):
        # char_003_kalts_1 / char_130_doberm_ex 都要归一到基础 id，
        # 否则票会被拆散到一堆没有音色文件的变体上，最终整条被丢弃
        base = FORM.sub(r"\1", base) if FORM.match(base) else base
        return re.sub(r"_ex$", "", base)
    m = AVG.match(base)
    if m:
        return "char_" + m.group(1)
    return ""


def has_voice(cid: str) -> bool:
    if not cid:
        return False
    cands = [cid]
    if FORM.match(cid):
        cands.append(FORM.sub(r"\1", cid))
    if cid.endswith("_ex"):                 # char_130_doberm_ex → char_130_doberm
        cands.append(cid[:-3])
    cands.append(re.sub(r"_ex$", "", FORM.sub(r"\1", cid)) if FORM.match(cid) else cid)
    for cand in cands:
        if (config.VOICES / f"{cand}.wav").is_file():
            return True
    return False



CN_TABLE_PATH = "cn/gamedata/excel/character_table.json"
CN_TABLE_URLS = (
    "https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master/"
    + CN_TABLE_PATH,
    "https://ghfast.top/https://raw.githubusercontent.com/ArknightsAssets/"
    "ArknightsGamedata/master/" + CN_TABLE_PATH,
    "https://gh-proxy.com/https://raw.githubusercontent.com/ArknightsAssets/"
    "ArknightsGamedata/master/" + CN_TABLE_PATH,
)
CN_TABLE_CACHE = "character_table_cn.json"


def _download_table() -> bytes:
    """22 MB 的 character_table：官方 raw 优先，失败换两个 GitHub 镜像。

    旧实现只有一个源 + 120s 超时；国内网络下拉 22 MB 很容易超时，而且失败了
    只打一行「忽略」—— 名字映射会静默缺掉所有「投票投不出来」的角色
    （煌、诗怀雅这类只靠官方表补名的），表现为配音页里她们掉进 NPC 池、
    音色名显示成剧本里的临时称呼（诗怀雅 → 富家女）。
    """
    import urllib.request
    last: Exception | None = None
    for url in CN_TABLE_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "terrastory"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read()
            if body and body.lstrip()[:1] == b"{":
                return body
            last = RuntimeError(f"unexpected body ({len(body)} B)")
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(last)


def table_names() -> dict[str, str]:
    """官方角色表里的「中文名 -> charId」。

    这是**权威来源**：投票只能猜出「这个名字大概率是谁」，而角色表直接写明了。
    新活动的新干员（如「莫菲丝」）在旧剧情里没出现过、投票投不出来，
    但角色表一更新就能立刻认出来，配音才不会掉进 NPC 兜底。
    """
    path = config.LIBRARY / CN_TABLE_CACHE
    raw = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        try:
            body = _download_table()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(body)
            tmp.replace(path)
            raw = json.loads(body)
        except Exception as exc:  # noqa: BLE001 - 没网就不加权威名，不影响投票
            print("", flush=True)
            print("[table] !! 官方角色表下载失败（三个源都不通）：" + str(exc)[:160],
                  flush=True)
            print("[table]    本次 name_map 会缺少只靠角色表补名的角色（如煌）；",
                  flush=True)
            print("[table]    旧 name_map 若还在会保留旧的。恢复网络后重跑本脚本即可。",
                  flush=True)
            return {}
    out = {}
    for cid, c in (raw or {}).items():
        nm = (c.get("name") or "").strip()
        if not nm or not cid.startswith("char_"):
            continue
        if GENERIC.match(nm) or OBJECT.match(nm):
            continue
        out.setdefault(nm, cid)
    return out

def main() -> None:
    votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    files = sorted(config.MEDIA.glob("*.json"))
    print(f"扫描 {len(files)} 份演出数据…", flush=True)

    for i, p in enumerate(files, 1):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for line in d.get("graph", {}).get("lines") or []:
            name = (line.get("spk_zh") or "").strip()
            art = (line.get("speakerArt") or "").strip()
            if not name or not art:
                continue
            cid = sprite_to_char(art)
            if not cid:
                continue
            votes[name][cid] += 1
        if i % 300 == 0:
            print(f"  {i}/{len(files)}", flush=True)

    out = {}
    dropped = 0
    for name, cnt in votes.items():
        total = sum(cnt.values())              # 含无名 NPC 票
        if total < 1:
            continue
        if GENERIC.match(name):                # 泛称不映射
            continue
        if OBJECT.search(name):                # 物件/媒介不是人
            continue
        if COMPOSITE.search(name):             # 多人合说（「陈&梁洵&左乐」）
            continue                          # 一票投给其中一个人的立绘，不能用
        npc_n = cnt.get(NPC_KEY, 0)
        op_items = [(c, n) for c, n in cnt.most_common() if c != NPC_KEY]
        if not op_items:
            dropped += 1                       # 全程都是无名 NPC 立绘 → 本来就不是干员
            continue
        # 主力干员必须有参考音频，否则没意义（顺着票数找第一个有声的）
        picked = None
        for c2, n2 in op_items:
            if has_voice(c2):
                picked = (c2, n2)
                break
        if not picked:
            dropped += 1
            continue
        cid, n = picked
        # 关键：占比要对「全部票」算，不能把 NPC 票丢出分母
        if n / total < MIN_SHARE:
            dropped += 1
            continue
        # 样本保护：总票数很少时，只有「全是干员票且毫无 NPC 票」才放行
        if total < 3 and npc_n:
            dropped += 1
            continue
        out[name] = {"charId": cid, "n": n, "total": total, "npc": npc_n}

    # 权威名兜底：投票投不出来的（新干员、首次登场角色）用角色表补上
    known_voices = {p.stem for p in config.VOICES.glob("char_*.wav")}
    seeded = 0
    for nm, cid in table_names().items():
        if nm in out or cid not in known_voices:
            continue
        out[nm] = {"charId": cid, "n": 0, "total": 0, "npc": 0, "source": "table"}
        seeded += 1
    if seeded:
        print(f"按官方角色表补名 {seeded} 条（投票没覆盖到的）")

    dst = config.VOICES / "name_map.json"
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n名字映射 {len(out)} 条 -> {dst}")
    print(f"无可用音色而丢弃 {dropped} 条")
    for k in list(out)[:15]:
        v = out[k]
        print(f"  {k:12s} -> {v['charId']:22s} ({v['n']}/{v['total']})")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
