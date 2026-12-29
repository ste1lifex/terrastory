# -*- coding: utf-8 -*-
"""为 PRTS ScenarioSimulator 引擎生成本地化数据表。

引擎读 6 个隐藏 <pre> 块：
  datas_txt      剧本原文
  datas_link     角色元数据 JSON（pos/size/array）—— 逗号分隔的 link 表
  datas_char     立绘名 → 图片 URL（扁表）
  datas_back     背景名 → 图片 URL（扁表）
  datas_audio    音频 JSON（含 sound_beta_2 占位）
  datas_override 覆盖表（可选）

资源 URL 由 system.assetUrl 决定：
  背景/图片  →  ${assetUrl}avg/{background|images}/{key}.png
  音频       →  ${assetUrl}{key.replace('sound_beta_2','audio')}.mp3
所以只要把 assetUrl 指向本地镜像根，资源就全离线。

本脚本产出 `_probe/oss/sim-data.json`，由 make_sim_host.py 注入页面。

用法：
    python pipeline/build_sim_data.py [--out _probe/oss/sim-data.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "data" / "assets"
MANIFEST = ASSETS / "manifest.json"
CHAR_META = ASSETS / "character.json"
OSS = ROOT / "_probe" / "oss"
PRTS_CHAR = OSS / "w_Data_Char.raw"
PRTS_BACK = OSS / "w_Data_Image.raw"
PRTS_AUDIO = OSS / "w_Data_Audio.raw"
# 立绘 CDN：torappu 上是 assets/avg/characters/<image>.png（image 来自 character.json）
CHAR_CHARACTER_CDN = "https://torappu.prts.wiki/assets/avg/characters/"


def load_manifest() -> dict:
    mf = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return mf.get("assets", mf)


def csv_pairs(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "," not in line:
            continue
        k, v = line.split(",", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def link_name(group: str, nm: str) -> str:
    """character.json 的 array[].name 在 datas_link 里被重写成什么。

    ``avg_4236_tmslot_1`` 的 ``5$1`` → ``avg_4236_tmslot_1-5$1``；
    ``char_325_bison_1`` 的 ``char_325_bison_2`` 本身已是完整名，保持原样。
    build_link() 和 build_char_map() 必须用同一套规则，否则引擎
    charFormat() 拿到的键在 datas_char 里查不到，立绘就不画。
    """
    # 大小写不敏感比较：npc_2004_Alty_1 这种组名带大写的，加前缀反而查不到
    return nm if nm.lower().startswith(group) else f"{group}-{nm}"


def item_image(group_meta: dict, item: dict) -> str | None:
    """立绘项 → CDN 相对路径（不带 .png）。

    * 平铺式（老角色/avg_npc_*）item 自带 ``image``，如
      ``AVG_char_501_Durin_1/AVG_char_501_Durin_1``
    * 变体式（``avg_*_1`` + ``$N`` 身体）item 带 ``face``，真实底图在
      ``groups[item.group].base``，如 ``avg_103_angel_1/avg_103_angel_1$1``
    """
    img = str(item.get("image") or "").strip()
    if img:
        return img
    groups = group_meta.get("groups") or []
    gi = item.get("group")
    if isinstance(gi, int) and 0 <= gi < len(groups):
        base = str(groups[gi].get("base") or "").strip()
        if base:
            return base
    face = str(item.get("face") or "").strip()
    if face:
        # face 形如 avg_103_angel_1/3$1，底图是同组的 avg_103_angel_1$<group>
        g = face.split("/", 1)[0]
        if isinstance(gi, int) and 0 <= gi < len(groups):
            return str(groups[gi].get("base") or "")
        return f"{g}/{g}$1"
    return None


def build_char_map(assets: dict) -> dict[str, str]:
    """datas_char：引擎键 -> 立绘 URL。

    引擎的键来自 ``datas_link[name].array[idx].name``（见 link_name()），
    所以这里对 character.json 的**每一组、每一个变体**都建一条：

    * 本地镜像里有这个变体 → ``/assets/characters/<group>/<file>.png``（离线可用）
    * 没有 → 保持线上 CDN 地址 ``https://torappu.prts.wiki/assets/avg/characters/...``
      （以前只给已镜像的 63 组建键，其余组引擎直接查不到键 → 立绘整片空白）

    本地文件按变体（``$N``）区分：arrayName 里 ``$`` 后面就是身体变体号。
    """
    # 本地镜像： {group: {variant: rel}}（变体回退用）+ {相对路径小写: rel}（精确命中用）
    files: dict[str, dict[str, str]] = {}
    by_rel: dict[str, str] = {}
    for key, meta in assets.items():
        if meta.get("cat") != "character":
            continue
        rel = meta.get("path") or key
        parts = rel.split("/")
        if len(parts) < 3:
            continue
        group = parts[1].lower()
        fname = parts[-1]
        variant_n = fname[len(parts[1]):].rsplit(".", 1)[0]   # '$1' / ''
        files.setdefault(group, {})[variant_n] = rel
        by_rel[rel.lower()] = rel

    out: dict[str, str] = {}
    meta = json.loads(CHAR_META.read_text(encoding="utf-8"))
    n_local = n_online = n_skip = 0
    for key, v in meta.items():
        group = str(key).lower()
        avail = files.get(group) or {}
        fallback = next(iter(avail.values())) if avail else None
        for item in (v.get("array") or []):
            nm = str(item.get("name") or "")
            if not nm:
                continue
            lname = link_name(group, nm).lower()   # 引擎把 datas_link 整体转小写后查表
            if not lname:
                continue
            # character.json 的 image/base 就是 CDN 上的真实相对路径（大小写敏感），
            # 本地镜像按同一路径找：命中 → 本地；否则 → 线上。
            img = item_image(v, item)
            rel = by_rel.get(f"characters/{img}.png".lower()) if img else None
            if not rel:
                # 精确路径不在镜像里：退而同变体 / 同组任意一张（有总比空白强）
                variant_n = "$" + nm.rsplit("$", 1)[-1] if "$" in nm else ""
                rel = avail.get(variant_n) or fallback
            if rel:
                out[lname] = "/assets/" + rel
                n_local += 1
                continue
            if img:
                out[lname] = CHAR_CHARACTER_CDN + img + ".png"
                n_online += 1
            else:
                n_skip += 1
    print(f"  datas_char: 本地 {n_local} 条 / 线上 {n_online} 条"
          f"{' / 无法解析 ' + str(n_skip) + ' 条' if n_skip else ''}"
          f" → 共 {len(out)} 键（来自 {len(meta)} 组）", flush=True)
    return out


def build_back_map(assets: dict) -> dict[str, str]:
    out = csv_pairs(PRTS_BACK)
    prts = len(out)
    n = 0
    for key, meta in assets.items():
        if meta.get("cat") not in ("background", "image"):
            continue
        rel = meta.get("path") or key
        stem = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        url = "/assets/" + rel
        # gridbg 会把键转成小写。保留真实文件名，兼容已有的混合大小写素材。
        for alias in (stem, stem.lower()):
            out[alias] = url
            out["bg_" + alias] = url
        n += 1
    print(f"  datas_back: PRTS {prts} 条 + 本地 {n} 条 → 共 {len(out)} 键", flush=True)
    return out


def build_link() -> str:
    """角色元数据：引擎用 data.link[name].array 找表情变体。

    关键：引擎 charFormat() 直接返回 array[idx].name，并拿它去 datas_char 里查表。
    游戏原始的 name 是 '5$1' 这种只有变体的形式，查不到；
    所以要重写成 '<group>$<n>'，与 datas_char 的键对齐。
    """
    meta = json.loads(CHAR_META.read_text(encoding="utf-8"))
    low: dict[str, dict] = {}
    for k, v in meta.items():
        key = str(k).lower()
        arr = []
        for item in (v.get("array") or []):
            item = dict(item)
            nm = str(item.get("name") or "")
            if nm:
                # '5$1' → 'avg_4236_tmslot_1-5$1'，与 datas_char 的键一致
                item["name"] = link_name(key, nm)
            arr.append(item)
        v = dict(v)
        v["array"] = arr
        low[key] = v
    print(f"  datas_link: {len(low)} 组角色元数据（array.name 已重写）", flush=True)
    return json.dumps(low, ensure_ascii=False, separators=(",", ":"))


def build_audio() -> str:
    """优先读本地剧本的音频变量，兼容仅有旧 Data_Audio 的工作区。"""
    variables = ROOT / "data" / "story" / "story_variables.json"
    source = variables if variables.is_file() else PRTS_AUDIO
    if not source.is_file():
        print("  datas_audio: 缺文件，留空", flush=True)
        return ""
    txt = source.read_text(encoding="utf-8-sig").strip()
    print(f"  datas_audio: {len(txt)} 字符（{source.name}）", flush=True)
    return txt


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OSS / "sim-data.json")
    args = ap.parse_args()

    if not MANIFEST.is_file():
        raise SystemExit(f"缺少 {MANIFEST}（先跑 pipeline/fetch_assets.py --meta）")
    if not CHAR_META.is_file():
        raise SystemExit(f"缺少 {CHAR_META}（先跑 pipeline/fetch_assets.py --meta）")
    assets = load_manifest()
    print(f"manifest: {len(assets)} 个资源", flush=True)

    data = {
        "link": build_link(),
        "char": build_char_map(assets),
        "back": build_back_map(assets),
        "audio": build_audio() or "{}",
        # 部分旧素材库有额外的 UI 按键音。按章下载不依赖这个可选文件。
        "hasButtonSound": (ASSETS / "music/general/g_ui/g_ui_btn_n.mp3").is_file(),
    }
    # 首启时 data/sim 还不存在（包内不带 data/），write_text 不会自动建目录。
    # 不建就会 FileNotFoundError，整个 bootstrap 停在这最后一步 —— 用户看到的是
    # 「进度 70% 卡住 + Errno 2」，其实素材都下完了。
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.out.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(args.out)
    print(f"→ {args.out} ({args.out.stat().st_size} 字节)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
