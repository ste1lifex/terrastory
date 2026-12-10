#!/usr/bin/env python
"""构建拼音 / 首字母索引（data/pinyin_index.json.gz）。

跑法：
    F:/commuting/envs/glm/Scripts/python.exe pipeline/build_pinyin_index.py
    ... --quiet

为什么要它：玩家用汉语输入法打角色名经常打错（「克恩伯」→「刻俄柏」），
字面倒排一条都命中不了。这里把「名字 → 全拼 / 首字母」单独建一份小索引，
查询侧（terrastory/search.py::pinyin_lookup）在字面命中很少时拿来兜底。

条目结构（top-level 是数组，和需求一致）：
    {"text": "刻俄柏", "py": "keebai", "ini": "keb",
     "kind": "operator", "ref": "char_2013_cerber"}
    {"text": "苦难摇篮", "py": "kunanyaolan", "ini": "knyl",
     "kind": "chapter", "ref": "苦难摇篮", "cid": "ak_obt_..."}   # cid 给界面跳转
    {"text": "塔妮", "py": "tani", "ini": "tn",
     "kind": "speaker", "ref": "char_4235_thumpy"}

来源：
    operator  data/library/character_table.json 的 name / appellation
    chapter   data/library/catalog.json 的 chapterTitle / tag
    speaker   data/voices/name_map.json 的键 + data/library/scene/*.json 的 spk_zh

拼音口径与查询侧共用 ``terrastory.search.pinyin_parts``，两边必须一致，
否则索引里存的首字母和查询算出来的对不上。

规模约 1.1 万条、gzip 后约 0.2 MB；构建 5–15 秒（要扫 2000+ 章正文取 spk_zh）。
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config  # noqa: E402
from terrastory.search import (  # noqa: E402
    PINYIN_META_PATH,
    PINYIN_PATH,
    PINYIN_VERSION,
    pinyin_parts,
)

# 同名时保留谁：干员正式名 > 章节名 > 说话人别名
_KIND_PRIORITY = {"operator": 3, "chapter": 2, "speaker": 1}
_KIND_ORDER = {"operator": 0, "chapter": 1, "speaker": 2}

# 这些不是「名字」，别进建议（不影响正常倒排搜索）
_SKIP = {"？？？", "???", "……", "…", "—", "选择", "选项", "旁白", "省略号"}

# 说话人标签常带装饰：刻俄柏？ / “士兵” —— 去掉后能和正式名合并成一条
_LEAD_WRAP = re.compile(r"^[“\"'「『\s]+")
_TRAIL_WRAP = re.compile(r"[”\"'」』\s]+$")
_TRAIL_PUNCT = re.compile(r"[？?！!。．，,、~～…]+$")


def _clean(text: str) -> str:
    if not text:
        return ""
    s = str(text).replace("\u200b", "").replace("\ufeff", "")
    s = " ".join(s.split())
    return s.strip()


def _clean_name(text: str) -> str:
    """名字型条目：去首尾引号 + 结尾问号/感叹号（说话人标签用）。"""
    s = _clean(text)
    s = _LEAD_WRAP.sub("", s)
    s = _TRAIL_WRAP.sub("", s)
    s = _TRAIL_PUNCT.sub("", s)
    return s.strip()


def _load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _collect_operators(entries: dict, chars: dict, name_map: dict) -> None:
    """干员正式名 + 代号（appellation）。"""
    for cid, row in chars.items():
        if not isinstance(row, dict):
            continue
        for field in ("name", "appellation"):
            text = _clean(row.get(field) or "")
            if text:
                _add(entries, text, "operator", cid)
    # name_map 的键是剧情里出现的名字：本身是干员名的会被 operator 覆盖，
    # 不是的（如「塔妮」→ 珊比）按 speaker 收，ref 仍指向 charId 供点击定位。
    for text, row in (name_map or {}).items():
        if isinstance(row, dict):
            cid = (row.get("charId") or "").strip()
        else:
            cid = ""
        _add(entries, _clean(text), "speaker", cid)


def _collect_chapters(entries: dict, raw: list, scene_ids: set[str]) -> None:
    """章节标题（chapterTitle）+ 章节 tag，ref 用标题本身，cid 给界面跳转。"""
    def rank(sid: str) -> tuple:
        # 有正文可跳 > 主线正片（main_level_main）> 其余；同 rank 先到先得
        return (sid in scene_ids, "main_level_main" in sid)

    best_title: dict[str, str] = {}
    best_tag: dict[str, str] = {}
    for e in raw or []:
        sid = (e.get("id") or "").strip()
        if not sid:
            continue
        for key, table in (("chapterTitle", best_title), ("tag", best_tag)):
            text = _clean(e.get(key) or "")
            if not text:
                continue
            cur = table.get(text)
            if cur is None or rank(sid) > rank(cur):
                table[text] = sid
    for text, sid in best_title.items():
        if sid in scene_ids:            # 没有正文的章节跳过去也是空页，别收
            _add(entries, text, "chapter", text, cid=sid)
    for text, sid in best_tag.items():
        if sid in scene_ids:
            _add(entries, text, "chapter", text, cid=sid)


def _collect_speakers(entries: dict, scene_dir: Path, name_map: dict, progress=print) -> int:
    """扫章节正文的 spk_zh，去重成说话人名。"""
    n = 0
    files = sorted(scene_dir.glob("*.json")) if scene_dir.is_dir() else []
    for i, path in enumerate(files, 1):
        try:
            sc = _load_json(path)
        except Exception as e:  # noqa: BLE001
            progress(f"[skip] {path.name}: {e}")
            continue
        for line in sc.get("lines") or []:
            spk = _clean(line.get("spk_zh") or "")
            if not spk:
                continue
            row = (name_map or {}).get(spk) or {}
            _add(entries, spk, "speaker", (row.get("charId") or "") if isinstance(row, dict) else "")
            n += 1
        if progress and i % 500 == 0:
            progress(f"[pinyin] 已扫 {i}/{len(files)} 章 · {len(entries)} 条")
    return n


def _add(entries: dict, text: str, kind: str, ref: str = "", cid: str | None = None) -> None:
    text = _clean(text) if kind == "chapter" else _clean_name(text)
    if not text or text in _SKIP:
        return
    # 先看已有条目够不够好，能保留就别算拼音（说话人一行一个，算拼音很贵）
    cur = entries.get(text)
    if cur is not None:
        cur_pri = _KIND_PRIORITY.get(cur["kind"], 0)
        if _KIND_PRIORITY[kind] < cur_pri:
            return
        if _KIND_PRIORITY[kind] == cur_pri:
            # 同 kind：已有 ref 就保留；否则补上 ref / cid。
            # 干员名优先 char_ 本尊（同名可能还有 trap_ 之类的素材）。
            if cur.get("ref"):
                if not (kind == "operator" and ref.startswith("char_")
                        and not cur["ref"].startswith("char_")):
                    return
            elif not ref:
                return
    parts, py, ini = pinyin_parts(text)
    if not py or not ini:
        return
    row = {"text": text, "py": py, "ini": ini, "kind": kind, "ref": ref}
    if cid:
        row["cid"] = cid
    entries[text] = row


def build(progress=print) -> dict:
    """构建并落盘，返回统计。"""
    t0 = time.time()
    entries: dict[str, dict] = {}

    lib = config.LIBRARY
    # 便携包只会下载 character_table_cn.json（build_name_map.py 的缓存名）；
    # character_table.json 是旧开发机上的文件名。两个都认，否则发布版的
    # 拼音搜索会完全没有干员名。
    chapter_table = next(
        (lib / nm for nm in ("character_table_cn.json", "character_table.json")
         if (lib / nm).is_file()),
        lib / "character_table.json",
    )
    catalog_file = lib / "catalog.json"
    name_map_file = config.VOICES / "name_map.json"

    chars: dict = {}
    if chapter_table.is_file():
        chars = _load_json(chapter_table)
    else:
        progress(f"[pinyin] 缺 character_table（cn）.json，跳过干员名")

    name_map: dict = {}
    if name_map_file.is_file():
        raw_nm = _load_json(name_map_file)
        if isinstance(raw_nm, dict):
            name_map = raw_nm
        # 兼容扁平 {名字: charId}
        elif isinstance(raw_nm, list):
            name_map = {str(x): {"charId": ""} for x in raw_nm}

    _collect_operators(entries, chars, name_map)
    n_after_ops = len(entries)

    raw_catalog: list = []
    if catalog_file.is_file():
        raw_catalog = _load_json(catalog_file)
    scene_dir = config.SCENE
    scene_ids = (
        {p.stem for p in scene_dir.glob("*.json")} if scene_dir.is_dir() else set()
    )
    _collect_chapters(entries, raw_catalog, scene_ids)
    n_after_chap = len(entries)

    _collect_speakers(entries, scene_dir, name_map, progress=progress)

    rows = sorted(
        entries.values(), key=lambda r: (_KIND_ORDER.get(r["kind"], 9), r["text"])
    )
    stats = {
        "entries": len(rows),
        "operator": sum(1 for r in rows if r["kind"] == "operator"),
        "chapter": sum(1 for r in rows if r["kind"] == "chapter"),
        "speaker": sum(1 for r in rows if r["kind"] == "speaker"),
        "sources": {
            "characterNames": n_after_ops,
            "withChapterNames": n_after_chap,
            "sceneFiles": len(scene_ids),
        },
        "buildSeconds": round(time.time() - t0, 2),
    }

    PINYIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PINYIN_PATH.with_name(PINYIN_PATH.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(PINYIN_PATH)
    size = PINYIN_PATH.stat().st_size
    stats["bytes"] = size
    stats["kb"] = round(size / 1024, 1)
    stats["buildSeconds"] = round(time.time() - t0, 2)

    try:
        meta = {
            "version": PINYIN_VERSION,
            "builtAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "stats": stats,
        }
        mt = PINYIN_META_PATH.with_name(PINYIN_META_PATH.name + ".tmp")
        mt.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        mt.replace(PINYIN_META_PATH)
    except Exception:  # noqa: BLE001
        pass

    progress(
        f"[pinyin] 索引已写入 {PINYIN_PATH} · {stats['entries']} 条 "
        f"（干员 {stats['operator']} / 章节 {stats['chapter']} / 说话人 {stats['speaker']}）"
        f" · {stats['kb']} KB · {stats['buildSeconds']}s"
    )
    return stats


def read_meta() -> dict:
    try:
        d = json.loads(PINYIN_META_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    stats = build(progress=(lambda *_: None) if args.quiet else print)
    print("[pinyin] 完成：" + " · ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
