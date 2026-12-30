"""剧情库读取层：目录 / 章节 / 演出数据 / 配音计划。

数据来自 data/library（由 pipeline/fetch_library.py 镜像），只读。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import config

LANGS = ("zh", "tw", "en", "ja", "ko")
LANG_LABEL = {"zh": "简体中文", "tw": "繁體中文", "en": "English", "ja": "日本語", "ko": "한국어"}

# 纯标点/省略号台词不送合成（GLM 会吐 0.1s 杂音）
_SPEAKABLE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

# 目录分类展示顺序
CATEGORY_ORDER = ["主线剧情", "活动剧情", "故事集", "集成战略", "干员密录", "干员档案", "干员模组"]
CATEGORY_KEY = {
    "主线剧情": "main",
    "活动剧情": "event",
    "故事集": "collection",
    "集成战略": "roguelike",
    "干员密录": "operator",
    "干员档案": "profile",
    "干员模组": "module",
}


# ---------------------------------------------------------------- 目录
def parse_catalog(raw: bytes) -> list[dict]:
    """启动、检查及覆盖已有目录时，共用与下载器一致的章节编号约束。"""
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise ValueError("本地剧情目录格式错误")
    seen = set()
    for row in rows:
        sid = row.get("id") if isinstance(row, dict) else None
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or sid in seen:
            raise ValueError("本地剧情目录的章节编号无效或重复")
        seen.add(sid)
    return rows


def _catalog_version() -> tuple[Path, int, int, int]:
    """分片下载器原子替换目录后，已启动的服务也能读到新版本。"""
    path = config.LIBRARY / "catalog.json"
    st = path.stat()
    return path, st.st_mtime_ns, st.st_size, st.st_ino


@lru_cache(maxsize=1)
def _catalog_raw(version: tuple) -> list[dict]:
    return parse_catalog(version[0].read_bytes())


def catalog_rows() -> list[dict]:
    return _catalog_raw(_catalog_version())


def has_catalog() -> bool:
    try:
        return bool(catalog_rows())
    except (OSError, ValueError, RecursionError):
        return False


def chapter_files(root: Path | None = None) -> dict:
    """下载器的可选校验记录。旧镜像没有记录，损坏的记录也不阻断旧版阅读。"""
    path = (root or config.LIBRARY) / "_chapter_files.json"
    try:
        st = path.stat()
        return _read_chapter_files(path, st.st_mtime_ns, st.st_size, st.st_ino)
    except (OSError, ValueError, RecursionError):
        return {}


@lru_cache(maxsize=1)
def _read_chapter_files(path: Path, stamp: int, size: int, ino: int) -> dict:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        return {}
    return {sid: row for sid, row in data.items() if isinstance(row, dict)
            and type(row.get("size", 1)) is int and row.get("size", 1) >= 0
            and type(row.get("mediaSize", 0)) is int and row.get("mediaSize", 0) >= 0
            and isinstance(row.get("script", ""), str)}


def scene_sizes() -> dict[str, int]:
    """启动只读目录项的大小；显式下载或修复时才核验分片内容。"""
    records = chapter_files()
    files = {}
    try:
        with os.scandir(config.SCENE) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                sid = entry.name[:-5]
                expected = records.get(sid, {}).get("size", st.st_size)
                if stat.S_ISREG(st.st_mode) and st.st_size and st.st_size == expected:
                    files[sid] = st.st_size
    except OSError:
        pass
    return files


def _available(path: Path, size: int | None = None) -> bool:
    try:
        st = path.stat()
        return stat.S_ISREG(st.st_mode) and st.st_size > 0 and (size is None or st.st_size == size)
    except OSError:
        return False


def _media_ready(path: Path, record: dict, sim: bool) -> bool:
    if record.get("media") != path.name:
        return _available(path)  # 不因升级遮掉无记录的旧演出。
    if record.get("pending") or not _available(path, record.get("mediaSize")):
        return False
    if not path.name.startswith("ak_"):
        return True
    # 全量下载先拿到媒体分片，再写剧本和演出索引。中途停止时保留可读正文。
    script = record.get("script")
    if not sim or not script:
        return sim
    if not re.fullmatch(r"(?:activities|obt)/[\w-]+(?:/[\w-]+)*", script):
        return False
    return _available(config.DATA / "story" / (script + ".txt"))


def has_unfinished_media(*, allow_pending: bool = False) -> bool:
    """批量下载只完成了媒体分片或尚未生成模拟器索引时，不能跳过补齐步骤。"""
    records = chapter_files()
    if not records:
        return False
    sim = _available(config.DATA / "sim" / "sim-data.json")
    return any(not sim or not row.get("mediaSize") or (row.get("pending") and not allow_pending)
               for sid, row in records.items() if sid.startswith("ak_") and row.get("media"))


@lru_cache(maxsize=1)
def playable_media_ids() -> frozenset[str]:
    """每个演出只计一次，is_* 是阅读用静态插图。"""
    records = chapter_files()
    sim = _available(config.DATA / "sim" / "sim-data.json")
    playable = set()
    for path in config.MEDIA.glob("*.json"):
        sid = path.stem.rsplit(".", 1)[0]
        if not sid.startswith("is_") and _media_ready(path, records.get(sid, {}), sim):
            playable.add(sid)
    return frozenset(playable)


def read_audio(folder: Path) -> dict | None:
    """只暴露能播放的索引行。老索引不知道全章句数，不能由行数推断已配齐。"""
    try:
        data = json.loads((folder / "index.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    keys = data.get("expectedKeys")
    expected = set(keys) if isinstance(keys, list) and all(isinstance(k, str) for k in keys) else None
    rows = {}
    for item in data["items"]:
        if not isinstance(item, dict):
            continue
        key, name = item.get("key"), item.get("file")
        if not isinstance(key, str) or not key or (expected is not None and key not in expected):
            continue
        if not isinstance(name, str) or not re.fullmatch(r"[^/:\\]+\.wav", name):
            continue
        try:
            info = (folder / name).stat()
            if stat.S_ISREG(info.st_mode) and info.st_size > 1000:
                rows[key] = item
        except (OSError, ValueError):
            continue
    data["items"] = list(rows.values())
    data["totalDur"] = round(sum(r["dur"] for r in rows.values() if isinstance(r.get("dur"), (int, float))), 3)
    data["expectedTotal"] = len(expected) if expected is not None else None
    return data


def audio_status(folder: Path) -> dict:
    data = read_audio(folder)
    return {"count": len(data["items"]) if data else 0, "total": data and data["expectedTotal"]}


@lru_cache(maxsize=512)
def _cached_audio_status(folder: Path, folder_stamp: int, index_stamp: int, size: int) -> dict:
    return audio_status(folder)


def audio_snapshot() -> dict:
    """按录音目录和索引的时间戳刷新，避免搜索时反复解析全部台词。"""
    result = {}
    for path in config.AUDIO.glob("*/index.json"):
        try:
            st = path.stat()
            status = _cached_audio_status(path.parent, path.parent.stat().st_mtime_ns, st.st_mtime_ns, st.st_size)
        except OSError:
            continue
        if status["count"]:
            result[path.parent.name] = status
    return result


def invalidate_library() -> None:
    """外部下载任务已发布新版本，让常驻后端重新读目录、正文和音色。"""
    for cached in (_catalog_raw, _entry_index, _read_chapter_files, playable_media_ids, scene, media, char_names,
                   name_map, name_to_char, _number_index, voice_aliases, npc_fallback_voice,
                   _voice_id_set, voice_labels, voice_catalog):
        cached.cache_clear()


def catalog() -> dict[str, Any]:
    """分类 -> 剧情组 -> 章节 的树。"""
    from .catalog_updates import publication_times

    buckets: dict[str, dict[str, list[dict]]] = {}
    media_ids = playable_media_ids()
    audio = audio_snapshot()
    scenes = scene_sizes()
    rows = catalog_rows()
    published = publication_times(rows)
    positions = {row["id"]: i for i, row in enumerate(rows)}
    for e in rows:
        cat = e.get("categoryTitle") or "其他"
        gid = e.get("groupId") or e["id"]
        buckets.setdefault(cat, {}).setdefault(gid, []).append(e)

    cats = []
    for cat in CATEGORY_ORDER + [c for c in buckets if c not in CATEGORY_ORDER]:
        if cat not in buckets:
            continue
        groups = []
        for gid, chapters in buckets[cat].items():
            chapters.sort(key=lambda x: (x.get("sequencePosition") or 0))
            head = chapters[0]
            groups.append(
                {
                    "id": gid,
                    "publishedAt": published.get(gid, 0),
                    "title": head.get("chapterTitle") or head.get("title_zh") or gid,
                    "titles": {
                        lg: head.get(f"chapterTitle_{lg}") or head.get("chapterTitle")
                        for lg in LANGS
                    },
                    "chapters": [
                        {
                            "id": c["id"],
                            "catalogOrder": positions[c["id"]],
                            "title": c.get("title_zh") or c["id"],
                            "titles": {
                                lg: c.get(f"title_{lg}") or c.get("title_zh") or c["id"]
                                for lg in LANGS
                            },
                            "tag": c.get("tag") or "",
                            "seq": c.get("sequencePosition") or 0,
                            "total": c.get("sequenceTotal") or 1,
                            "langs": c.get("availableLanguages") or ["zh"],
                            "operatorId": c.get("operatorId"),
                            # 生成页只列已镜像章节，搜索页筛选「有配音」也用它
                            "hasScene": c["id"] in scenes,
                            # 演出页（#/play）只列有演出数据的章节；缺了这个字段，
                            # 纯 uvicorn / 浏览器模式拿不到 hasMedia，演出页就是空的
                            "hasMedia": c["id"] in media_ids and c["id"] in scenes,
                            "hasAudio": c["id"] in audio,
                            "audioStatus": audio.get(c["id"]),
                        }
                        for c in chapters
                    ],
                }
            )
        groups.sort(key=lambda g: (g["chapters"][0]["seq"], g["id"]))
        cats.append({"key": CATEGORY_KEY.get(cat, cat), "title": cat, "groups": groups})

    return {
        "categories": cats,
        "chapter_count": len(rows),
        "languages": [{"code": k, "label": v} for k, v in LANG_LABEL.items()],
    }


@lru_cache(maxsize=1)
def _entry_index(version: tuple) -> dict[str, dict]:
    return {row["id"]: row for row in _catalog_raw(version)}


def entry(scene_id: str) -> dict | None:
    return _entry_index(_catalog_version()).get(scene_id)


# ---------------------------------------------------------------- 章节
@lru_cache(maxsize=64)
def scene(scene_id: str) -> dict:
    p = config.SCENE / f"{scene_id}.json"
    if not p.is_file():
        raise FileNotFoundError(f"章节未镜像: {scene_id}")
    return json.loads(p.read_text(encoding="utf-8"))


def media_path(scene_id: str) -> Path | None:
    record = chapter_files().get(scene_id, {})
    sim = _available(config.DATA / "sim" / "sim-data.json")
    return next((p for p in sorted(config.MEDIA.glob(f"{scene_id}.*.json"))
                 if _media_ready(p, record, sim)), None)


@lru_cache(maxsize=64)
def media(scene_id: str) -> dict | None:
    p = media_path(scene_id)
    if not p:
        return None
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 文本处理
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BRACE_RE = re.compile(r"\{[^}]*\}")

# Unity 富文本标签（剧本原文里是给游戏内 Text 组件用的）。白名单只清游戏真会用的
# 那几个，别误伤 <PRTS's First Functional Test>、<The Romance of Ives> 这种正文。
_RICH_P = re.compile(r"<p=\d+>", re.IGNORECASE)
_RICH_END = re.compile(r"</>")
_RICH_TAG = re.compile(
    r"</?(?:color|b|i|u|s|size|p|link|material|alpha|quad|sprite)\b[^<>]*>",
    re.IGNORECASE,
)


def strip_rich(text):
    """去掉 Unity 富文本标签（<color=#000000>…</color>、<i>、<size=…>、<p=1>…</>）。

    全站剧本有 928 处 <color>、1765 处 <p=N> / </>，不清就会当正文露出来。
    <p=N> 是**分段**不是无意义标签：换成换行；直接删会把
    「…六号实验室」和「1102年1月18日」粘成一句。
    只用于展示 / 朗读，不动 data/library/ 的原始镜像。
    """
    if not isinstance(text, str):
        return text
    text = text.replace("\\n", "\n")
    if "<" not in text:
        return text
    t = _RICH_P.sub("\n", text)      # 段落起点 → 换行（先处理，别被 _TAG_RE 吃掉）
    t = _RICH_END.sub("", t)         # <p=N>…</> 的空闭合
    t = _RICH_TAG.sub("", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.lstrip("\n")


def clean_text(s: str) -> str:
    """去掉演出标记 / 富文本标签，留下可朗读的纯文本。"""
    if not s:
        return ""
    s = strip_rich(s)                 # 富文本先按白名单清（<p=N> 变换行、</> 去掉）
    s = _TAG_RE.sub("", s)            # 兜底：剩下的未知标签
    s = _BRACE_RE.sub("", s)
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def line_text(line: dict, lang: str = "zh") -> str:
    return clean_text(line.get(lang) or line.get("zh") or "")


# ---------------------------------------------------------------- 人物名表
@lru_cache(maxsize=1)
def char_names() -> dict[str, str]:
    """charId -> 中文名（来自 gamedata 的 character_table）。

    目录里可能有两个文件名：``character_table.json``（老开发机手工放的）和
    ``character_table_cn.json``（``pipeline/build_name_map.py`` 在首启 pinyin
    步骤下载的那个）。**便携包只会产生后者** —— 以前这里只读前者，于是发布版
    ``char_names()`` 永远是空的：
      * 配音页音色名退回剧本里的临时称呼（诗怀雅 → 富家女）；
      * ``_voice_candidates`` 的「按编号回退」全部失效（煌的化名立绘
        char_017_homura_3 找不到 char_017_huang）。
    """
    for name in ("character_table_cn.json", "character_table.json"):
        p = config.LIBRARY / name
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict) and d:
            return {k: (v.get("name") or "").strip()
                    for k, v in d.items() if isinstance(v, dict)}
    return {}


# ---------------------------------------------------------------- 播放序列
_FORM_SUFFIX = re.compile(r"^(char_\d+_[a-z0-9]+?)_\d+$")


@lru_cache(maxsize=1)
def name_map() -> dict[str, str]:
    """说话人名 -> charId（由 pipeline/build_name_map.py 统计全站得出）。

    存在的意义：剧情里同一角色会用多个立绘出场，其中一些是无名 NPC 素材
    （avg_npc_*），剧本却给了有名有姓的说话人。只按立绘查音色会让这些句子
    掉进佩丽卡兜底，和有配音的角色混在一起。
    """
    p = config.VOICES / "name_map.json"
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return {k: (v.get("charId") or "") for k, v in raw.items() if v.get("charId")}


@lru_cache(maxsize=1)
def name_to_char() -> dict[str, str]:
    """官方角色名 -> charId（``char_names()`` 的反查）。

    运行期兜底，不依赖 name_map.json 是否完整：官方表是权威名字，id 也一定
    是正式 charId。便携包首启时如果 GitHub 拉不下来、或旧版 name_map 还没重建，
    只靠「投票」补不出首次登场 / 化名立绘的角色（实测：煌的立绘是
    char_017_homura_3，投票按 slug 找不到音色 → 整条被丢弃，只剩联网下载的
    角色表能补她）。名字对上了就直接用她自己的参考音色。
    """
    out: dict[str, str] = {}
    for cid, nm in char_names().items():
        nm = (nm or "").strip()
        if not nm or not cid.startswith("char_"):
            continue
        out.setdefault(nm, cid)
    return out


@lru_cache(maxsize=None)
def _number_index() -> dict[int, str]:
    """编号 -> 干员 charId（只收「一号一人」的，撞号的直接不入表）。"""
    idx: dict[int, str] = {}
    dup: set[int] = set()
    for cid in char_names():
        m = re.match(r"char_(\d+)_", cid)
        if not m:
            continue
        n = int(m.group(1))
        if n in idx and idx[n] != cid:
            dup.add(n)
        idx.setdefault(n, cid)
    for n in dup:
        idx.pop(n, None)
    return idx


def _unique_by_number(char_id: str) -> str:
    m = re.match(r"char_(\d+)_", char_id or "")
    if not m:
        return ""
    return _number_index().get(int(m.group(1)), "")


@lru_cache(maxsize=1)
def voice_aliases() -> dict[str, str]:
    """手动别名表：同一个人的「旧编号/错拼编号」→ 正式 charId。

    编号不是永远不变的：可露希尔早年剧情立绘是 char_007_closre，
    成为可玩干员后编号改成 char_4228_closur；char_204na_platnm 是
    char_204_platnm 的错拼。这类靠编号推不出来，只能显式列。
    """
    p = config.VOICES / "aliases.json"
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _voice_candidates(char_id: str):
    """charId 可能带形态后缀（char_002_amiya_1 是阿米娅的升变形态），
    先试原样，再退回基础形态，最后按**编号**回退。

    编号回退是必要的：剧情里会用真名/化名做立绘 slug，例如
    `char_341_amona_2`（西蒙娜）其实就是 `char_341_sntlla`（寒檀）本人，
    `char_017_homura_3` 就是 `char_017_huang`（煌）。
    slug 不同、编号相同 → 同一个人。

    只在「该编号在角色表里唯一对应一个干员」时才回退，避免撞号。
    """
    seen: set[str] = set()

    def emit(c: str):
        if c and c not in seen:
            seen.add(c)
            return c
        return None

    def push(c: str):
        v = emit(c)
        if v:
            out.append(v)

    out: list[str] = []
    push(char_id)
    push(voice_aliases().get(char_id, ""))
    # 形态不规整的 id（char_204na_platnm_1）FORM 匹配不到，统一剥一次尾部数字
    push(voice_aliases().get(re.sub(r"_\d+$", "", char_id), ""))
    m = _FORM_SUFFIX.match(char_id)
    if m:
        push(m.group(1))
        push(voice_aliases().get(m.group(1), ""))
    fam = _unique_by_number(char_id)
    if fam and (not m or fam != m.group(1)):
        push(fam)
    return out


def playback_lines(scene_id: str) -> list[dict]:
    """把「章节正文」和「演出数据」合并成一条播放序列。

    章节正文只有文本与 spk_*，没有 speakerArt；演出数据（story-media）才有
    speakerArt 和演出 cue。两者共用同一套 line id，按 id 合并即可。
    """
    sc = scene(scene_id)
    base = {r.get("id"): r for r in (sc.get("lines") or [])}
    md = media(scene_id)
    if not md:
        rows = [dict(r) for r in (sc.get("lines") or [])]
        for r in rows:
            for lg in LANGS:
                if r.get(lg):
                    r[lg] = strip_rich(r[lg])
        return rows

    out: list[dict] = []
    for m in md.get("graph", {}).get("lines") or []:
        row = dict(base.get(m.get("id")) or {})
        row.update({k: v for k, v in m.items() if v is not None})
        for lg in LANGS:  # spk_* 只在正文里有，别被演出数据覆盖成空
            k = f"spk_{lg}"
            if (base.get(m.get("id")) or {}).get(k):
                row[k] = base[m.get("id")][k]
        for lg in LANGS:                     # 富文本标签不该进正文
            if row.get(lg):
                row[lg] = strip_rich(row[lg])
        out.append(row)
    for row in out:
        row["spk"] = speaker_of(row)[0]
    return out


def speaker_of(line: dict) -> tuple[str, str | None]:
    """返回 (显示名, charId|None)。charId 用于选参考音色。"""
    art = (line.get("speakerArt") or "").strip()
    name = (line.get("spk_zh") or "").strip()
    char_id = None
    if art.lower().startswith("char_"):
        char_id = art.split("#")[0].split("$")[0].strip().lower()
    if not name and char_id:
        names = char_names()
        for cand in _voice_candidates(char_id):
            if names.get(cand):
                name = names[cand]
                break
    return name, char_id


# ---------------------------------------------------------------- NPC 音色池
# 终末地角色的中文配音（end_*，见 data/voices/end_voices.json）。
# 这些角色基本没在方舟本体出现，用来配无名 NPC / 旁白不会和干员撞车。
NARRATION_VOICE = "_npc"                 # 旁白：佩丽卡（data/voices/_npc.wav）

_FALLBACK_WARNED = [False]


def _warn_missing_narration(vid: str) -> None:
    if _FALLBACK_WARNED[0]:
        return
    _FALLBACK_WARNED[0] = True
    print(f"[voice] 缺少 data/voices/_npc.wav（终末地参考音色），"
          f"旁白 / NPC 暂用 {vid} 代替；补齐参考音色并重启后恢复", flush=True)


@lru_cache(maxsize=1)
def npc_fallback_voice() -> str:
    """旁白 / NPC 的兜底参考音色。

    正常安装有 ``data/voices/_npc.wav``（佩丽卡）→ 永远返回 ``_npc``，行为不变。
    便携包不带 ``data/``，``_npc`` / ``end_admin_*`` 由首启的
    ``pipeline/fetch_reserved_voices.py`` 从公共仓 seed 下载；下载失败时退回
    一个稳定的干员音色，先保证能出声（否则 VoiceBank 会直接 FileNotFoundError）。
    """
    if (config.VOICES / f"{NARRATION_VOICE}.wav").is_file():
        return NARRATION_VOICE
    cands = sorted(
        p.stem for p in config.VOICES.glob("char_*.wav")
        if (config.VOICES / f"{p.stem}.txt").is_file()
    )
    if cands:
        h = int(hashlib.md5(b"npc-fallback").hexdigest()[:8], 16)
        vid = cands[h % len(cands)]
        _warn_missing_narration(vid)
        return vid
    return NARRATION_VOICE

# 「再旅者」= 终末地里和方舟本体是同一个人的角色（同一 CV / 同一角色）。
# 用它们配无名 NPC 会和干员本人撞声（演员表和观众都分不清），所以从 NPC 池里剔除。
# 只有这 7 个，其余（洛茜 end_rossi、陈千语的 aft 后代角色等）都安全。
#   艾尔黛拉 end_ardelia        洁尔佩塔 end_gilberta  （安洁莉娜）
#   骏卫     end_pogranichnik   莱万汀   end_laevatain （史尔特尔）
#   提弗洛斯 end_typhoeus       小刻     end_kay       （刻俄柏）
#   昼雪     end_snowshine
NPC_RECAST = (
    "end_ardelia", "end_gilberta", "end_pogranichnik", "end_laevatain",
    "end_typhoeus", "end_kay", "end_snowshine",
)

# 收缩后只用两个「管理员」(Endministrator) 音色 —— 终末地里它们是玩家角色，
# 男/女两套中文配音，做无名 NPC 不抢干员的戏。
#   end_admin_f  女管理员（CV 木雅瑞林）  data/voices/end_admin_f.wav
#   end_admin_m  男管理员（CV 杨超然）    data/voices/end_admin_m.wav
# 其余 end_* 音色（含旁白用的埃特拉）一律不再用；旁白改回佩丽卡 `_npc`。
NPC_MALE = ["end_admin_m"]
NPC_FEMALE = ["end_admin_f"]
NPC_MIXED = ["end_admin_f"]   # 无线索时默认女管理员（用户定的口径）

# 剔除再旅者之前的旧池子。只给 npc_cast.json 迁移用（把已生成 wav 的音色钉住），
# 运行时不要再引用，也不要再改这个顺序 —— 改了就没法复现旧分配。
LEGACY_NPC_MALE = ["end_wulfgard", "end_pogranichnik", "end_minghe",
                   "end_catcher", "end_antal", "end_dapan"]
LEGACY_NPC_FEMALE = ["end_rossi", "end_xaihi", "end_zhuangfangyi", "end_snowshine",
                     "end_fluorite", "end_ardelia", "end_gilberta", "end_yvonne"]
LEGACY_NPC_MIXED = LEGACY_NPC_FEMALE + LEGACY_NPC_MALE

# 性别线索（宁可判错也不要把老人配成少女，所以词表取明确称谓）
_MALE_HINT = ("父亲", "先生", "男声", "男性", "少年", "叔叔", "大爷", "老头", "兄弟",
              "男人", "男子", "大叔", "老汉", "老爷子", "男孩", "小子")
_FEMALE_HINT = ("母亲", "夫人", "少女", "女孩", "女声", "女性", "姐姐", "阿姨", "女士",
                "女人", "女子", "姑娘", "老太太", "老板娘", "女孩们")


def _pool_for(name: str, male: list[str], female: list[str], mixed: list[str]) -> list[str]:
    if any(k in name for k in _MALE_HINT):
        return male
    if any(k in name for k in _FEMALE_HINT):
        return female
    return mixed


def npc_pool_kind(name: str) -> str:
    """名字的性别线索 -> "male" / "female" / "mixed"（无线索）。"""
    pool = _pool_for(name, NPC_MALE, NPC_FEMALE, NPC_MIXED)
    if pool is NPC_MALE:
        return "male"
    if pool is NPC_FEMALE:
        return "female"
    return "mixed"


def _stable_pick(name: str, pool: list[str]) -> str:
    """稳定哈希挑音色：同一个名字永远落在同一个音色上。"""
    if not pool:
        return npc_fallback_voice()
    h = int(hashlib.md5(name.encode("utf-8")).hexdigest()[:8], 16)
    for cand in (pool[h % len(pool)],) + tuple(pool):
        if (config.VOICES / f"{cand}.wav").is_file():
            return cand
    return npc_fallback_voice()


def legacy_npc_voice(name: str) -> str:
    """剔除再旅者之前的分配结果（旧池子 + 旧哈希）。迁移用，别的地方别调。"""
    return _stable_pick(
        name, _pool_for(name, LEGACY_NPC_MALE, LEGACY_NPC_FEMALE, LEGACY_NPC_MIXED)
    )


def fresh_npc_voice(name: str) -> str:
    """当前池子（已剔除 7 个再旅者）下的稳定分配。"""
    return _stable_pick(name, _pool_for(name, NPC_MALE, NPC_FEMALE, NPC_MIXED))


# ---------------------------------------------------------------- NPC 分配表
# data/voices/npc_cast.json : {"说话人名": "end_xxx"}
#
# 换池子 / 改哈希都不该让已经生成的 wav 失效，所以分配结果落盘持久化：
# 分配过一次的说话人以后永远用同一个音色（表里写什么就是什么）。
# 想改某个人的音色，直接改这张表，或跑 pipeline/redub_affected.py 重配。
NPC_CAST_FILE = "npc_cast.json"

_NPC_CAST: dict[str, str] | None = None
_NPC_CAST_LOCK = threading.Lock()


def npc_cast_path() -> Path:
    return config.VOICES / NPC_CAST_FILE


def _read_npc_cast() -> dict[str, str]:
    p = npc_cast_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v.strip()}


def npc_cast() -> dict[str, str]:
    """整张分配表（进程内缓存，首次读盘）。"""
    global _NPC_CAST
    if _NPC_CAST is None:
        _NPC_CAST = _read_npc_cast()
    return _NPC_CAST


def npc_cast_update(mapping: dict[str, str]) -> dict[str, str]:
    """写入若干条分配（合并 + 原子替换），返回写入后的整张表。

    先重读盘再合并，避免 app / gen_chapter 两个进程互相覆盖对方新分配的条目。
    """
    global _NPC_CAST
    clean = {str(k): str(v) for k, v in (mapping or {}).items() if k and v}
    if not clean:
        return npc_cast()
    with _NPC_CAST_LOCK:
        merged = _read_npc_cast()      # 以盘为准：别的进程删掉的条目不能被本地缓存复活
        merged.update(clean)
        p = npc_cast_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(
            json.dumps(dict(sorted(merged.items())), ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        os.replace(tmp, p)
        _NPC_CAST = merged
    return merged


def npc_cast_replace(mapping: dict[str, str]) -> dict[str, str]:
    """整张表原子重写（迁移 / 重置用；运行时的分配请用 npc_cast_update）。"""
    global _NPC_CAST
    clean = {str(k): str(v) for k, v in (mapping or {}).items() if k and v}
    with _NPC_CAST_LOCK:
        p = npc_cast_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(
            json.dumps(dict(sorted(clean.items())), ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        os.replace(tmp, p)
        _NPC_CAST = clean
    return clean


def _pick_npc_voice(name: str) -> str:
    """说话人 -> NPC 音色。先查持久化分配表，没命中就分配并写回表。

    表里写什么就用什么，但再旅者音色永远不接受（否则又会和干员本人撞声），
    这种条目会被就地改成过滤后池子里的合法音色。
    """
    if not name:
        return npc_fallback_voice()
    vid = npc_cast().get(name)
    if vid and vid not in NPC_RECAST and (config.VOICES / f"{vid}.wav").is_file():
        # 性别线索优先于表：表里若写着与线索矛盾的性别，重新分配
        # （典型：「电话里男人的声音」早期被分到女声，靠这条纠正）
        pool = _pool_for(name, NPC_MALE, NPC_FEMALE, NPC_MIXED)
        if pool is NPC_MIXED or vid in pool:
            return vid
    vid = fresh_npc_voice(name)
    if vid != npc_cast().get(name) and (config.VOICES / f"{vid}.wav").is_file():
        npc_cast_update({name: vid})
    return vid


def voice_for(line: dict) -> tuple[str, str]:
    """决定这条台词用谁的音色。返回 (voiceId, 理由)。"""
    art = (line.get("speakerArt") or "").strip().lower()
    name = (line.get("spk_zh") or "").strip()
    char_id = art.split("#")[0].split("$")[0] if art.startswith("char_") else ""
    # avg_1015_aglna2_1 这种：立绘 id 里嵌了干员 id，取出来换 char_1015_aglna2
    if not char_id and art.startswith("avg_"):
        m2 = re.match(r"^avg_(\d+_[a-z0-9]+?)(?:_\d+)?$", art)
        if m2:
            char_id = "char_" + m2.group(1)
    if char_id:
        for cand in _voice_candidates(char_id):
            if (config.VOICES / f"{cand}.wav").is_file():
                return cand, "operator"
    # 立绘是无名 NPC，但剧本给了有名角色 -> 按名字反查该角色的主力干员
    if name:
        named = name_map().get(name) or name_to_char().get(name)
        if named:
            for cand in _voice_candidates(named):
                if (config.VOICES / f"{cand}.wav").is_file():
                    return cand, "operator-by-name"
        # 多人合说（「安洁莉娜&塔妮」）：拆开取第一个能映射到干员的人。
        # 合说名本身不进 name_map（会污染常用名），但配音总得给个音色，
        # 用其中一人的声音比塞给 NPC 合理。
        parts = [x for x in re.split(r"[&＆+＋/／、]", name) if x.strip()]
        if len(parts) > 1:
            for part in parts:
                pv = (name_map().get(part.strip())
                      or name_to_char().get(part.strip()))
                if not pv:
                    continue
                for cand in _voice_candidates(pv):
                    if (config.VOICES / f"{cand}.wav").is_file():
                        return cand, "operator-by-composite"
    if name:
        return _pick_npc_voice(name), "npc"
    return npc_fallback_voice(), "narration"


# ---------------------------------------------------------------- 配音计划
def _screen_cast(rows):
    '''隐藏日志的姓名贴纸只作标签。紧随其后的字幕继承姓名，保留原有剧本行号。'''
    sources = {}
    speaker = ""
    for idx, row in enumerate(rows):
        if row.get("type") != "screen":
            speaker = ""
            yield idx, row
            continue
        source = row.get("source") or {}
        asset, pos = source.get("asset"), source.get("sourceIndex")
        if asset and isinstance(pos, int) and pos >= 0:
            if asset not in sources:
                root = (config.DATA / "story").resolve()
                path = (root / (asset + ".txt")).resolve()
                try:
                    sources[asset] = (path.read_text("utf-8-sig").splitlines()
                                      if path.is_relative_to(root) else [])
                except (OSError, UnicodeError):
                    sources[asset] = []
            lines = sources[asset]
            if pos < len(lines) and re.search(r'\bhidelog\s*=\s*"?true', lines[pos], re.I):
                speaker = (row.get("zh") or "").strip()
                continue
        if speaker and not row.get("spk_zh"):
            row = {**row, "spk_zh": speaker, "spk": speaker}
        speaker = ""
        yield idx, row


def build_cast(scene_id: str, lang: str = "zh") -> dict:
    """把一章拆成可逐句配音的任务清单。"""
    e = entry(scene_id) or {}
    items: list[dict] = []
    for idx, line in _screen_cast(playback_lines(scene_id)):
        t = line.get("type")
        if t in ("dialogue", "screen", "prose"):
            # strip_rich 会把 <p=N> 分段变成换行；合成只关心措辞，压成空格
            # （tn.normalize 对换行也只是一律当空白，这里顺手统一）
            text = strip_rich(line_text(line, lang)).replace("\n", " ").strip()
            if not text or not _SPEAKABLE.search(text):
                continue
            name, _ = speaker_of(line)
            vid, why = voice_for(line)
            items.append(
                {
                    "key": str(line.get("id") or f"{scene_id}:{idx}"),
                    "i": idx,
                    "type": t,
                    "speaker": name,
                    "voice": vid,
                    "why": why,
                    "text": text,
                }
            )
        elif t == "choice":
            for j, opt in enumerate(line.get("options") or []):
                text = clean_text(opt.get(lang) or opt.get("zh") or "")
                if not text or not _SPEAKABLE.search(text):
                    continue
                items.append(
                    {
                        "key": f"{line.get('id')}-opt{j}",
                        "i": idx,
                        "type": "choice",
                        "speaker": "选择",
                        "voice": npc_fallback_voice(),
                        "why": "choice",
                        "text": text,
                    }
                )
    voices = sorted({it["voice"] for it in items})
    return {
        "sceneId": scene_id,
        "lang": lang,
        "title": (e.get("title_zh") or scene_id),
        "chapter": e.get("chapterTitle"),
        "items": items,
        "voices": voices,
        "chars": sum(len(it["text"]) for it in items),
    }


# ---------------------------------------------------------------- 音色库 / 定制映射
# 配音生成页要列出所有参考音色，并把「说话人 → 音色」映射回传给 gen_chapter。
# 约定：无说话人的句子归到「旁白」这一组；选择项归到「选择」。
NARRATION_KEY = "旁白"


# 终末地音色只保留这三个（用户试听后决定：多个终末地音色会喧宾夺主）
KEYS_END = ("_npc", "end_admin_f", "end_admin_m")
END_KEEP = frozenset(KEYS_END)


def voice_ids() -> tuple[str, ...]:
    """data/voices 下可用的参考音色 id（不含扩展名）。

    文件里还有 20 多个 end_* 终末地音色，但不在下拉框里露出，
    免得用户选到会抢干员戏的音色。
    """
    return tuple(sorted(
        p.stem for p in config.VOICES.glob("*.wav")
        if not p.stem.startswith("end_") or p.stem in END_KEEP
    ))


@lru_cache(maxsize=1)
def _voice_id_set() -> frozenset[str]:
    return frozenset(voice_ids())


MIN_LABEL_VOTES = 8


def _is_person_name(name: str) -> bool:
    """这个「名字」像不像一个人。

    剧本里会用「熟悉的声音」「缪尔赛思的声音」「屏风后的女声」这类描述来当说话人，
    映射到角色本身是对的（确实是那个人的声音），但作为下拉框标签很难看。
    只用来决定**展示名**，不影响 sound 匹配。
    """
    if not name:
        return False
    # 中文名/代号通常 2–4 字；「维多利亚游客？」「圣堂巡卫们」这种明显不是名字
    if re.fullmatch(r"[\u4e00-\u9fff·]{2,4}", name):
        pass
    elif re.fullmatch(r"[A-Za-z][A-Za-z' .\-]{1,20}", name):   # 英文代号
        pass
    else:
        return False
    if re.search(r"[？！?！…、，,。]", name):
        return False
    if "的" in name:
        return False
    if re.search(r"[&＆+＋/／、]", name):        # 多人合说
        return False
    # 身份/职业类描述（「富家女」「叙拉古官员」「杂货市场老板」「医疗干员」），
    # 这类是某一章的临时称呼，不是她的名字 —— 下拉框该显示正式名。
    # 注意不要把真代号误伤：「弑君者」「巡林者」「见行者」都是干员代号，不在此列。
    if re.search(r"(干员|员工|职员|官员|议员|老板|店主|学徒|侍女|仆人|侍从|"
                 r"司机|店员|守卫|卫兵|士兵|队长|长官|将军|首领|记者|护士|医生|"
                 r"老师|教授|学生|研究员|技师|工程师|画家|歌手|演员|乐师|作家|"
                 r"工人|农民|渔夫|矿工|村民|难民|囚犯|犯人|富家女|大小姐|商贩|游客|巡卫|商|贩|客)$", name):
        return False
    if re.search(r"(声音|回音|响声|嘶声|杂音|录音|广播|播报|装置|系统|机器)$", name):
        return False
    return True


@lru_cache(maxsize=1)
def voice_labels() -> dict[str, str]:
    """charId -> 展示用中文名（name_map 反查，退回 character_table）。"""
    best: dict[str, tuple[int, str]] = {}
    best_clean: dict[str, tuple[int, str]] = {}
    p = config.VOICES / "name_map.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raw = {}
        for name, v in raw.items():
            if not isinstance(v, dict):
                continue
            cid = (v.get("charId") or "").strip()
            if not cid or not name:
                continue
            try:
                n = int(v.get("total") or v.get("n") or 0)
            except Exception:  # noqa: BLE001
                n = 0
            if cid not in best or n > best[cid][0]:
                best[cid] = (n, name)
            # 另外记一份「像人名」的最优，展示时优先用它
            # 临时称呼（首次登场时的「维多利亚游客？」「水果商贩」）票数极低，
            # 用票数门槛把它们挡在展示名之外（塔妮 572 / 拉维妮娅 986 vs 1–6）
            if _is_person_name(name) and n >= MIN_LABEL_VOTES and (
                    cid not in best_clean or n > best_clean[cid][0]):
                best_clean[cid] = (n, name)
    names = char_names()
    out: dict[str, str] = {}
    for vid in voice_ids():
        label = (best_clean.get(vid) or best.get(vid, (0, "")))[1]
        # 实在只有「冷静的猎人」这种描述名时，退回角色表正式名
        # 只有这是「像人名的称呼」且票数够高，才把它当展示名；
        # 否则退回角色表正式名（「水果商贩」3 票 → 芙蓉）
        if label and (not _is_person_name(label)
                      or best.get(vid, (0, ""))[0] < MIN_LABEL_VOTES):
            label = names.get(vid) or label
        if not label:
            for cand in _voice_candidates(vid):
                label = best.get(cand, (0, ""))[1] or names.get(cand) or ""
                if label:
                    break
        if not label and vid.startswith("char_"):
            label = names.get(vid) or ""
        if vid == "_npc":
            # 默认用来配旁白，但她叫佩丽卡；和两个管理员统一成「名字（终末地）」
            label = "佩丽卡（终末地）"
        out[vid] = label
    return out


@lru_cache(maxsize=1)
def voice_catalog() -> list[dict]:
    """所有参考音色，供下拉框使用：[{id, name, official, npc}]。

    name  = 剧情里的常用称呼（name_map 反查，如 塔妮）
    official = gamedata 角色表里的正式名（如 珊比 / 凯尔希），可能不同，前端并列显示
    """
    labels = voice_labels()
    names = char_names()
    out = []
    for vid in voice_ids():
        official = names.get(vid) or ""
        if not official:
            for cand in _voice_candidates(vid):
                official = names.get(cand) or ""
                if official:
                    break
        # 下拉框只显示干员代号；剧情称呼（塔妮/小大厨/万笙笙）放 story，
        # 仅供搜索联想，不参与展示。
        label = labels.get(vid) or ""
        display = official or label          # 下拉框显示的名字：优先代号
        if vid == "end_admin_m":
            label = "男管理员（终末地）"
        elif vid == "end_admin_f":
            label = "女管理员（终末地）"
        display = official or label
        out.append(
            {
                "id": vid,
                "name": display,
                "official": "",
                "story": "" if not label or label == display else label,
                "npc": vid in END_KEEP,
            }
        )
    return out


def cast_group(speaker: str | None) -> str:
    """说话人 → 映射表行 key（无说话人的句子统一叫「旁白」）。"""
    s = (speaker or "").strip()
    return s or NARRATION_KEY


def apply_cast_override(cast: dict, mapping: dict | None) -> dict:
    """把 {说话人: voiceId} 覆盖到 build_cast() 的逐句清单上。

    - 只接受真实存在的音色文件，非法值忽略（保持原判定），不会让合成阶段
      掉进 VoiceBank 的 _npc 兜底。
    - 「旁白」只改无说话人的句子；有名字的 NPC（同为 _npc）不受影响。
    """
    if not mapping or not isinstance(mapping, dict):
        return cast
    valid = _voice_id_set()
    clean: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(v, str):
            continue
        key, vid = str(k).strip(), v.strip()
        if key and vid in valid:
            clean[key] = vid
    if not clean:
        cast["override"] = {}
        return cast
    used: dict[str, str] = {}
    for it in cast.get("items") or []:
        key = cast_group(it.get("speaker"))
        vid = clean.get(key)
        if vid:
            it["voice"] = vid
            it["why"] = "override"
            it["overridden"] = True
            used[key] = vid
    cast["voices"] = sorted({it["voice"] for it in cast.get("items") or []})
    cast["override"] = used
    cast["overrideApplied"] = len(used)
    return cast


def cast_summary(scene_id: str, lang: str = "zh", mapping: dict | None = None) -> dict:
    """章节的「说话人 → 音色」视图（配音生成页右侧面板的数据）。"""
    cast = apply_cast_override(build_cast(scene_id, lang), mapping)
    e = entry(scene_id) or {}
    groups: dict[str, dict] = {}
    for it in cast["items"]:
        key = cast_group(it.get("speaker"))
        g = groups.get(key)
        if g is None:
            g = {
                "speaker": key,
                "narration": key == NARRATION_KEY,
                "choice": key == "选择",
                "count": 0,
                "chars": 0,
                "voices": {},
                "whys": {},
            }
            groups[key] = g
        g["count"] += 1
        g["chars"] += len(it.get("text") or "")
        g["voices"][it.get("voice")] = g["voices"].get(it.get("voice"), 0) + 1
        why = it.get("why") or ""
        g["whys"][why] = g["whys"].get(why, 0) + 1

    rows = []
    for key, g in groups.items():
        main_voice = max(g["voices"].items(), key=lambda kv: (kv[1], kv[0]))[0]
        main_why = max(g["whys"].items(), key=lambda kv: kv[1])[0]
        rows.append(
            {
                "speaker": key,
                "narration": g["narration"],
                "choice": g["choice"],
                "count": g["count"],
                "chars": g["chars"],
                "voice": main_voice,
                "override": bool(g["voices"].get(main_voice)) and main_why == "override",
                "voiceCounts": g["voices"],
                "why": main_why,
            }
        )
    # 有名有姓的说话人按句数降序，旁白/选择固定排在最后
    rows.sort(key=lambda r: (r["narration"] or r["choice"], -r["count"], r["speaker"]))
    return {
        "sceneId": scene_id,
        "title": e.get("title_zh") or scene_id,
        "chapter": e.get("chapterTitle"),
        "category": e.get("categoryTitle"),
        "lang": lang,
        "total": len(cast["items"]),
        "chars": cast["chars"],
        "speakers": rows,
        "usedVoices": cast["voices"],
        "defaultVoices": {r["speaker"]: r["voice"] for r in rows},
        "override": cast.get("override") or {},
    }
