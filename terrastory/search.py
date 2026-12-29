"""全站搜索：倒排索引构建 + 查询 + 自动重建。

索引落盘在 ``data/search_index.json.gz``（生成物，data/ 不入库）。

**自动构建**（应用内，不需要任何命令）：app.py 启动时后台线程检查索引 ——
缺失 / 比 ``data/library`` 里最新的章节旧 / 章节数变了 / 版本不符 —— 需要就
自己重建。构建期间 ``/api/search`` 返回 ``building: true`` + 进度，不报错；
``/api/search/status`` 给出 ready/building/percent/docs/chapters/builtAt。
侧车文件 ``data/search_index.meta.json`` 记录构建时的输入快照，判新旧不必
解压 20 MB 索引。``pipeline/build_search_index.py`` 只是手动重建的入口，保留。

为什么不是每次扫盘：2061 章 / 40 万句正文 ≈ 850 万字，逐次读 scene+media
要几十分钟。这里一次构建：

  chapters  章节元信息（标题、活动组、分类、语言、是否已配音）
  docs      逐句 [章节下标, 阅读器行号, 说话人下标, 原文]
  postings  字 → 文档 id 的倒排（delta-varint + base64，按需解码）
            标题也编进同一份 postings（id = len(docs) + 章节下标）

查询：关键词的每个字取倒排求交 → 原文 count() 验证连续匹配 → 按命中
密度排序 → 每章去重。单字 / 双字都支持（中文没有词边界，按字索引）。
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import re
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

from . import config, library

INDEX_VERSION = 4
INDEX_PATH = config.DATA / "search_index.json.gz"
LEGACY_PATH = config.DATA / "search_index.json"
# 侧车元信息：构建时的输入快照（判新旧不用解压索引本体）
META_PATH = config.DATA / "search_index.meta.json"

# 拼音索引（pipeline/build_pinyin_index.py 生成）：名字 → 全拼 / 首字母
PINYIN_VERSION = 1
PINYIN_PATH = config.DATA / "pinyin_index.json.gz"
PINYIN_META_PATH = config.DATA / "pinyin_index.meta.json"

_MARK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9]")
_CLEAN_CHAR = re.compile(r"[\s\u200b\ufeff]+")


# ---------------------------------------------------------------- 编码
def pack_ids(ids) -> str:
    """升序文档 id → delta varint + base64（gzip 还会再压一遍）。"""
    ids = sorted(set(int(v) for v in ids))
    buf = bytearray()
    prev = 0
    for v in ids:
        d = v - prev
        prev = v
        while d >= 0x80:
            buf.append((d & 0x7F) | 0x80)
            d >>= 7
        buf.append(d)
    return base64.b64encode(bytes(buf)).decode("ascii")


def unpack_ids(blob: str) -> list[int]:
    raw = base64.b64decode(blob)
    out: list[int] = []
    prev = 0
    val = 0
    shift = 0
    for b in raw:
        val |= (b & 0x7F) << shift
        if b & 0x80:
            shift += 7
        else:
            prev += val
            out.append(prev)
            val = 0
            shift = 0
    return out


def _chars(s: str) -> set[str]:
    """索引用的字符集：CJK / 拉丁 / 数字，跳过标点空白。"""
    return set(_MARK.findall(s.lower()))


def _reader_visible(line: dict) -> bool:
    """和 web/app.js 的 pickText 过滤保持一致，保证行号能直接用于 #/read?line=N。"""
    if (line.get("type") == "choice") and (line.get("options") or []):
        return True
    return any(line.get(lg) for lg in library.LANGS)


def loose_pattern(qn: str, gap: int = 4) -> re.Pattern | None:
    """「只记得几个字」的兜底：字与字之间允许 ≤gap 个其它字。

    例：搜「赛车天赋」也能命中「你可能有赛车的天赋」。
    """
    chars = list(qn)
    if len(chars) < 3:
        return None
    return re.compile((".{0,%d}?" % gap).join(re.escape(c) for c in chars), re.I)


def line_search_text(line: dict, lang: str = "zh") -> str:
    """一行台词的可搜索正文（选择项拼起来；正文走 clean_text）。"""
    if (line.get("type") == "choice") and (line.get("options") or []):
        opts = [
            library.clean_text(o.get(lang) or o.get("zh") or "")
            for o in line.get("options") or []
        ]
        return " ／ ".join(o for o in opts if o)
    return library.line_text(line, lang)


# ================================================================ 拼音兜底
# 玩家用汉语输入法打角色名经常打错（「克恩伯」→「刻俄柏」），字面倒排一条
# 都命中不了。这里读 ``data/pinyin_index.json.gz``（名字 → 全拼 / 首字母），
# 在字面命中很少时给「你说的可能是」建议。索引口径见 pipeline/build_pinyin_index.py，
# 拼音切分函数两边共用 ``pinyin_parts``。
#
# 打分优先级（高 → 低）：
#   1. 首字母完全一致         keb   == keb
#   2. 全拼完全一致           keebai == keebai
#   3. 首字母编辑距离 ≤ 1     keb   ~ kel
#   4. 全拼编辑距离 ≤ 2       keenbo ~ keebai（同首字母、长度 ±2 桶内算）
# 例：克恩伯 → keenbo/keb；刻俄柏 → keebai/keb → 首字母一致命中。
_PY_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[A-Za-z]+")
_PY_LETTERS = re.compile(r"^[A-Za-z]+$")
_CJK_ANY = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_PY_STATE: dict = {"tried": False, "lazy": None, "tone_style": None}

# 名字长度上限：再长就是整句话，不是名字了
_PY_MAX_QUERY = 24
_PY_TIER = {
    "ini-exact": 1000.0,
    "py-exact": 900.0,
    "ini-edit1": 700.0,
    "py-edit2": 500.0,
}
# 同分档内的小加权：干员名/章节名比 NPC 别名更可能是用户要找的
_PY_KIND = {"operator": 15.0, "chapter": 12.0, "speaker": 8.0}
_PY_KIND_ORDER = {"operator": 0, "chapter": 1, "speaker": 2}


def _pypinyin():
    """懒加载 pypinyin（缺依赖时搜索照常工作，只是没有拼音建议）。"""
    if not _PY_STATE["tried"]:
        _PY_STATE["tried"] = True
        try:
            from pypinyin import Style, lazy_pinyin

            _PY_STATE["lazy"] = lazy_pinyin
            _PY_STATE["tone_style"] = Style.TONE
        except Exception:  # noqa: BLE001
            pass
    return _PY_STATE["lazy"], _PY_STATE["tone_style"]


def _is_cjk(s: str) -> bool:
    return bool(s) and ("\u3400" <= s[0] <= "\u4dbf" or "\u4e00" <= s[0] <= "\u9fff")


def pinyin_parts(text: str) -> tuple[list[str], str, str]:
    """名字 → (音节表, 全拼, 首字母)。

    索引构建与查询共用这一份，口径必须一致。只取汉字和拉丁字母，数字 /
    标点 / 间隔号丢掉（「7-18 · 行动前」→ xingdongqian / xdq）。
    """
    lazy, _ = _pypinyin()
    if not text or lazy is None:
        return [], "", ""
    parts: list[str] = []
    for m in _PY_RUN.finditer(str(text)):
        run = m.group(0)
        if _is_cjk(run):
            try:
                parts.extend(str(x).lower() for x in lazy(run))
            except Exception:  # noqa: BLE001
                continue
        else:
            parts.append(run.lower())
    parts = [p for p in parts if p]
    return parts, "".join(parts), "".join(p[0] for p in parts)


def tone_pinyin(text: str) -> str:
    """界面显示用的带声调全拼（刻俄柏 → kè é bó）。只给建议里的几条算。"""
    lazy, style = _pypinyin()
    if not text or lazy is None or style is None:
        return ""
    out: list[str] = []
    for m in _PY_RUN.finditer(str(text)):
        run = m.group(0)
        if _is_cjk(run):
            try:
                out.extend(str(x).lower() for x in lazy(run, style=style))
            except Exception:  # noqa: BLE001
                continue
        else:
            out.append(run.lower())
    return " ".join(x for x in out if x)


def _lev(a: str, b: str, cutoff: int = 2) -> int:
    """带上限的编辑距离；超过 cutoff 直接返回 cutoff+1（banded DP，短串够快）。"""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > cutoff:
        return cutoff + 1
    inf = cutoff + 1
    prev = [inf] * (lb + 1)
    prev[0] = 0
    for j in range(1, min(lb, cutoff) + 1):
        prev[j] = j
    for i in range(1, la + 1):
        cur = [inf] * (lb + 1)
        cur[0] = i
        rowmin = i
        lo = max(1, i - cutoff)
        hi = min(lb, i + cutoff)
        ai = a[i - 1]
        for j in range(lo, hi + 1):
            cost = 0 if ai == b[j - 1] else 1
            v = prev[j - 1] + cost
            t = prev[j] + 1
            if t < v:
                v = t
            t = cur[j - 1] + 1
            if t < v:
                v = t
            cur[j] = v
            if v < rowmin:
                rowmin = v
        if rowmin > cutoff:
            return inf
        prev = cur
    return prev[lb]


_EDITS_LETTERS = "abcdefghijklmnopqrstuvwxyz"


def _edits1(s: str, cap: int = 12) -> set[str]:
    """编辑距离恰好 1 的全部字符串（用来查「首字母差一个」）。"""
    out: set[str] = set()
    n = len(s)
    if n > cap:
        return out
    for i in range(n):
        out.add(s[:i] + s[i + 1:])
    for i in range(n):
        for c in _EDITS_LETTERS:
            if c != s[i]:
                out.add(s[:i] + c + s[i + 1:])
    for i in range(n + 1):
        for c in _EDITS_LETTERS:
            out.add(s[:i] + c + s[i:])
    return out


class PinyinIndex:
    """读盘后的拼音索引：条目 + 按首字母 / 全拼 / (首字母, 长度) 分桶。"""

    __slots__ = ("entries", "by_ini", "by_py", "by_first_len", "path", "count", "loadedAt")

    def __init__(self, rows: list[dict], path: Path):
        self.path = path
        self.entries = rows
        self.by_ini: dict[str, list[dict]] = {}
        self.by_py: dict[str, list[dict]] = {}
        self.by_first_len: dict[str, dict[int, list[dict]]] = {}
        for row in rows:
            self.by_ini.setdefault(row["ini"], []).append(row)
            self.by_py.setdefault(row["py"], []).append(row)
            self.by_first_len.setdefault(row["py"][0], {}).setdefault(
                len(row["py"]), []
            ).append(row)
        self.count = len(rows)
        self.loadedAt = time.time()

    @classmethod
    def load(cls, path: Path) -> "PinyinIndex":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            raise ValueError("pinyin index 顶层不是数组")
        rows: list[dict] = []
        for e in raw:
            if not isinstance(e, dict):
                continue
            text = e.get("text")
            py = e.get("py")
            ini = e.get("ini")
            kind = e.get("kind")
            if not (text and py and ini and kind):
                continue
            row = {"text": str(text), "py": str(py), "ini": str(ini), "kind": str(kind)}
            row["ref"] = str(e.get("ref") or "")
            if e.get("cid"):
                row["cid"] = str(e["cid"])
            # 纯拉丁条目（英文代号 / 部署物名）只参与精确匹配，
            # 否则「keb」的编辑距离邻居会被一堆英文名字占满
            row["lat"] = not bool(_CJK_ANY.search(str(text)))
            rows.append(row)
        return cls(rows, path)


_PINYIN_LOCK = threading.Lock()
_PINYIN_INDEX: PinyinIndex | None = None
_PINYIN_ERROR: str | None = None
_PINYIN_CHECK_AT = 0.0
_PINYIN_THREAD: threading.Thread | None = None


def get_pinyin_index(force: bool = False) -> PinyinIndex | None:
    """懒加载拼音索引；缺失 / 损坏时返回 None（搜索不受影响）。"""
    global _PINYIN_INDEX, _PINYIN_ERROR, _PINYIN_CHECK_AT
    if _PINYIN_INDEX is not None and not force:
        return _PINYIN_INDEX
    with _PINYIN_LOCK:
        if _PINYIN_INDEX is not None and not force:
            return _PINYIN_INDEX
        now = time.time()
        if not force and _PINYIN_ERROR and now - _PINYIN_CHECK_AT < 5.0:
            return None
        _PINYIN_CHECK_AT = now
        if not PINYIN_PATH.is_file():
            _PINYIN_ERROR = "missing"
            _PINYIN_INDEX = None
            return None
        try:
            _PINYIN_INDEX = PinyinIndex.load(PINYIN_PATH)
            _PINYIN_ERROR = None
        except Exception as e:  # noqa: BLE001
            _PINYIN_ERROR = f"{type(e).__name__}: {e}"
            _PINYIN_INDEX = None
            return None
        return _PINYIN_INDEX


def pinyin_index_info() -> dict:
    """/api/search/status 用：不加载索引，只读侧车 meta。"""
    meta: dict = {}
    try:
        meta = json.loads(PINYIN_META_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    ready = PINYIN_PATH.is_file()
    stats = meta.get("stats") or {}
    entries = int(stats.get("entries") or 0) if ready else 0
    if not entries and _PINYIN_INDEX is not None:
        entries = _PINYIN_INDEX.count
    return {
        "ready": ready,
        "version": meta.get("version") or PINYIN_VERSION,
        "entries": entries,
        "kb": round(PINYIN_PATH.stat().st_size / 1024, 1) if ready else 0,
        "builtAt": meta.get("builtAt") if ready else None,
        "loaded": _PINYIN_INDEX is not None,
        "error": _PINYIN_ERROR,
    }


def ensure_pinyin_ready_async(force: bool = False) -> dict:
    """拼音索引缺失时在后台构建一次（data/ 是生成物，新环境不该手跑命令）。"""
    global _PINYIN_THREAD
    if PINYIN_PATH.is_file() and not force:
        return {"started": False, "ready": True}
    with _PINYIN_LOCK:
        if _PINYIN_THREAD is not None and _PINYIN_THREAD.is_alive():
            return {"started": False, "building": True}
        t = threading.Thread(target=_pinyin_build_worker, name="ts-pinyin-build", daemon=True)
        _PINYIN_THREAD = t
        t.start()
    return {"started": True, "building": True}


def warm_pinyin() -> None:
    """预热：pypinyin 首导入 + 索引反序列化都放到启动阶段，别让第一次
    「克恩伯」查询多等 100–200 ms。"""
    try:
        _pypinyin()
        get_pinyin_index()
    except Exception:  # noqa: BLE001
        pass


def _pinyin_build_worker() -> None:
    try:
        if str(config.ROOT) not in sys.path:
            sys.path.insert(0, str(config.ROOT))
        from pipeline.build_pinyin_index import build as _build_pinyin

        stats = _build_pinyin(progress=(lambda *_: None))
        get_pinyin_index(force=True)
        print(f"[pinyin] 索引自动构建完成：{stats}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[pinyin] 索引自动构建失败：{e!r}", flush=True)


def pinyin_lookup(query: str, limit: int = 8) -> list[dict]:
    """「你说的可能是」：按拼音 / 首字母找可能的真名。

    - 查询是纯字母（``keb`` / ``keebai``）→ 同时当首字母和全拼查
    - 查询是汉字（``克恩伯``）→ 先转 pinyin/lazy_pinyin 再比对

    返回 ``[{text, py, ini, kind, ref, score, by, cid, tone}]``，按分数降序。
    索引缺失时返回 ``[]``，绝不抛异常给搜索主流程。
    """
    try:
        return _pinyin_lookup(query, limit)
    except Exception:  # noqa: BLE001
        return []


def _pinyin_lookup(query: str, limit: int = 8) -> list[dict]:
    q = (query or "").strip()
    if not q or len(q) > _PY_MAX_QUERY:
        return []
    idx = get_pinyin_index()
    if idx is None or not idx.entries:
        return []
    if _MARK.search(q) is None:
        return []

    if _PY_LETTERS.fullmatch(q):
        # 纯字母：既可能是首字母（keb），也可能是全拼（keebai）
        qpy = q.lower()
        qini = qpy
        if len(qpy) < 2:
            return []
    else:
        _parts, qpy, qini = pinyin_parts(q)
        # 单字不猜：「晨」和「陈」首字母都是 c，猜出来全是噪音
        if not qpy or len(qini) < 2:
            return []

    found: dict[str, dict] = {}
    cjk_query = bool(_CJK_ANY.search(q))

    def put(row: dict, tier: str, by: str, penalty: int) -> None:
        text = row["text"]
        if text == q:
            return
        # 纯拉丁名字：汉字查询里完全跳过；模糊档（编辑距离）也跳过，
        # 只在纯字母查询的精确档里露脸（ceobe / amiya 这类英文代号）。
        if row.get("lat") and (cjk_query or by in ("ini-edit1", "py-edit2")):
            return
        score = (
            _PY_TIER[tier]
            + _PY_KIND.get(row["kind"], 0)
            - 4.0 * min(max(penalty, 0), 8)
        )
        old = found.get(text)
        if old is not None and old["score"] >= score:
            return
        found[text] = {
            "text": text,
            "py": row["py"],
            "ini": row["ini"],
            "kind": row["kind"],
            "ref": row.get("ref") or "",
            "cid": row.get("cid") or "",
            "score": round(score, 1),
            "by": by,
        }

    # 1) 首字母完全一致 —— 最高优先级（克恩伯 keb == 刻俄柏 keb）
    for row in idx.by_ini.get(qini, ()):
        put(row, "ini-exact", "ini-exact", _lev(qpy, row["py"], 8))

    # 2) 全拼完全一致（「苦难遥蓝」kunanyaolan == 「苦难摇篮」kunanyaolan）
    for row in idx.by_py.get(qpy, ()):
        put(row, "py-exact", "py-exact", _lev(qini, row["ini"], 8))

    # 3) 首字母编辑距离 ≤ 1
    for variant in _edits1(qini):
        for row in idx.by_ini.get(variant, ()):
            if row["ini"] == qini:
                continue
            put(row, "ini-edit1", "ini-edit1", _lev(qpy, row["py"], 8) + 1)

    # 4) 全拼编辑距离 ≤ 2（同首字母分桶 + 长度 ±2，避免全表扫描）
    by_len = idx.by_first_len.get(qpy[0], {})
    if by_len:
        n = len(qpy)
        for length in range(max(1, n - 2), n + 3):
            for row in by_len.get(length, ()):
                if row["py"] == qpy:
                    continue
                d = _lev(qpy, row["py"], 2)
                if d <= 2:
                    put(row, "py-edit2", "py-edit2", d + 2)

    rows = sorted(
        found.values(),
        key=lambda r: (
            -r["score"],
            _PY_KIND_ORDER.get(r["kind"], 9),
            len(r["text"]),
            r["text"],
        ),
    )
    out: list[dict] = []
    for r in rows[: max(1, min(int(limit or 8), 50))]:
        r["tone"] = tone_pinyin(r["text"])
        out.append(r)
    return out


# ---------------------------------------------------------------- 构建
def build_index(lang: str = "zh", progress=print, on_progress=None) -> dict:
    """扫全站章节建索引并落盘，返回统计。约 1–3 分钟（要读全部章节正文）。

    ``on_progress(done, total, docs, seconds)``：每 5 章回调一次，给
    ``/api/search/status`` 报进度（不依赖解析标准输出的日志）。

    落盘用「临时文件 + 原子替换」：构建中途被结束（用户关应用）只会留下
    ``*.tmp``，不会出现半截索引；下次启动重新构建即可，天然可重入。
    """
    inputs = scan_inputs()
    cat = library.catalog()
    chapters: list[list] = []
    docs: list[list] = []
    speakers: list[str] = [""]
    speaker_idx: dict[str, int] = {"": 0}
    postings: dict[str, list[int]] = defaultdict(list)
    title_postings: dict[str, list[int]] = defaultdict(list)
    n_lines = 0
    n_title_chars = 0

    entries = [
        (c, g, ch)
        for c in cat.get("categories") or []
        for g in c.get("groups") or []
        for ch in g.get("chapters") or []
    ]
    t0 = time.time()
    for k, (c, g, ch) in enumerate(entries):
        sid = ch.get("id")
        if not sid:
            continue
        scene_file = config.SCENE / f"{sid}.json"
        if not scene_file.is_file():
            continue
        try:
            lines = library.playback_lines(sid)
        except Exception as e:  # noqa: BLE001
            progress(f"[skip] {sid}: {e}")
            continue
        ci = len(chapters)
        chapters.append(
            [
                sid,
                ch.get("title") or sid,
                g.get("title") or "",
                c.get("title") or "",
                ch.get("tag") or "",
                ch.get("langs") or ["zh"],
                bool(ch.get("hasAudio")),
            ]
        )
        title_text = " ".join(
            x for x in (ch.get("title") or "", g.get("title") or "", ch.get("tag") or "") if x
        )
        for chx in _chars(title_text):
            title_postings[chx].append(ci)
        n_title_chars += len(title_text)

        ri = 0
        for line in lines:
            if not _reader_visible(line):
                continue
            text = line_search_text(line, lang)
            if text and _MARK.search(text):
                typ = line.get("type")
                spk = library.speaker_of(line)[0]
                if not spk and typ == "choice":
                    spk = "选择"
                si = speaker_idx.get(spk)
                if si is None:
                    si = len(speakers)
                    speaker_idx[spk] = si
                    speakers.append(spk)
                di = len(docs)
                docs.append([ci, ri, si, text])
                for chx in _chars(text):
                    postings[chx].append(di)
                for chx in _chars(spk):
                    postings[chx].append(di)
            ri += 1
        n_lines += ri
        if on_progress is not None and ((k + 1) % 5 == 0 or (k + 1) == len(entries)):
            try:
                on_progress(k + 1, len(entries), len(docs), round(time.time() - t0, 1))
            except Exception:  # noqa: BLE001
                pass
        if (k + 1) % 200 == 0:
            progress(
                f"[build] {k + 1}/{len(entries)} 章 · {len(docs)} 句 · "
                f"{len(postings)} 字 · {time.time() - t0:.0f}s"
            )

    nd = len(docs)
    for chx, ids in title_postings.items():
        postings[chx].extend(nd + ci for ci in ids)
    packed = {ch: pack_ids(ids) for ch, ids in postings.items() if ids}
    stats = {
        "chapters": len(chapters),
        "docs": len(docs),
        "lines": n_lines,
        "chars": sum(len(p) for p in packed),
        "titleChars": n_title_chars,
        "speakers": len(speakers),
        "buildSeconds": round(time.time() - t0, 1),
    }
    raw = {
        "version": INDEX_VERSION,
        "builtAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "lang": lang,
        "stats": stats,
        "chapters": chapters,
        "speakers": speakers,
        "docs": docs,
        "postings": packed,
    }
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_name(INDEX_PATH.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(raw, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(INDEX_PATH)
    try:
        LEGACY_PATH.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    size = INDEX_PATH.stat().st_size
    stats["bytes"] = size
    stats["mb"] = round(size / 1024 / 1024, 1)
    if on_progress is not None:
        try:
            on_progress(len(entries), len(entries), len(docs), round(time.time() - t0, 1))
        except Exception:  # noqa: BLE001
            pass
    write_meta(stats, inputs, lang)
    progress(f"[build] 索引已写入 {INDEX_PATH} ({stats['mb']} MB)")
    return stats


# ---------------------------------------------------------------- 查询
class Searcher:
    def __init__(self, raw: dict, path: Path):
        self.path = path
        self.version = raw.get("version")
        self.built_at = raw.get("builtAt")
        self.stats = raw.get("stats") or {}
        self.lang = raw.get("lang") or "zh"
        self.chapters: list[list] = raw.get("chapters") or []
        self.speakers: list[str] = raw.get("speakers") or [""]
        self.docs: list[list] = raw.get("docs") or []
        self.postings: dict[str, str] = raw.get("postings") or {}
        self._decoded: dict[str, list[int]] = {}
        self._lock = threading.Lock()
        self._lower: list[str] = [str(d[3]).lower() for d in self.docs]
        self.n_docs = len(self.docs)

    # -- 倒排
    def _ids(self, ch: str) -> list[int]:
        hit = self._decoded.get(ch)
        if hit is not None:
            return hit
        blob = self.postings.get(ch)
        ids = unpack_ids(blob) if blob else []
        with self._lock:
            if len(self._decoded) > 3000:  # 别把整本字典都缓存住
                self._decoded.clear()
            self._decoded[ch] = ids
        return ids

    def _candidates(self, qn: str) -> list[int]:
        chars = sorted(set(_MARK.findall(qn)))
        if not chars:
            return []
        lists = []
        for ch in chars:
            if ch not in self.postings:
                return []
            lists.append(self._ids(ch))
        lists.sort(key=len)
        if len(lists) == 1:
            return lists[0]
        base = set(lists[0])
        for other in lists[1:]:
            if not base:
                break
            base.intersection_update(other)
        return sorted(base)

    # -- 单条打分
    def _snippet(self, text: str, qn: str, width: int = 34) -> tuple[str, int]:
        low = text.lower()
        i = low.find(qn)
        if i < 0:
            s = text[: width * 2]
            return (s + ("…" if len(text) > len(s) else "")), -1
        start = max(0, i - width)
        end = min(len(text), i + len(qn) + width)
        s = text[start:end]
        at = i - start + (1 if start > 0 else 0)
        return (("…" if start > 0 else "") + s + ("…" if end < len(text) else "")), at

    def search(
        self,
        q: str,
        category: str | None = None,
        dubbed: bool | None = None,
        lang: str | None = None,
        limit: int = 50,
        per_chapter: int = 2,
        chapters: list[str] | None = None,
        pinyin: bool | None = None,
    ) -> dict:
        """``pinyin``: None=自动（字面命中 <5 才跑）/ True=强制 / False=关掉。"""
        t0 = time.time()
        q = (q or "").strip()
        qn = q.lower()
        cats = {c.strip() for c in (category or "").split(",") if c.strip()}
        chap_filter = set(chapters or [])
        meta = self.chapters
        limit = max(1, min(int(limit or 50), 200))
        per_chapter = max(1, min(int(per_chapter or 2), 10))

        if not qn or not _MARK.search(qn):
            return {
                "q": q,
                "results": [],
                "suggest": [],
                "matched": 0,
                "truncated": False,
                "tookMs": 0,
                "stats": self.stats,
            }

        audio = library.audio_snapshot()

        def ok_chapter(ci: int) -> bool:
            c = meta[ci]
            if cats and c[3] not in cats:
                return False
            if dubbed is True and c[0] not in audio:
                return False
            if lang and lang not in (c[5] or []):
                return False
            if chap_filter and c[0] not in chap_filter:
                return False
            return True

        cand = self._candidates(qn)
        hits: list[dict] = []
        exact = 0

        def push(h: dict) -> None:
            hits.append(h)

        for did in cand:
            if did >= self.n_docs:
                ci = did - self.n_docs
                if ci >= len(meta) or not ok_chapter(ci):
                    continue
                c = meta[ci]
                title_text = " ".join(
                    x for x in (c[1], c[2], c[4]) if x
                )
                occ = title_text.lower().count(qn)
                if not occ:
                    continue
                exact += 1
                push(
                    {
                        "kind": "title",
                        "chapterId": c[0],
                        "title": c[1],
                        "chapter": c[2],
                        "category": c[3],
                        "tag": c[4],
                        "dubbed": c[0] in audio, "audioStatus": audio.get(c[0]),
                        "langs": c[5] or [],
                        "line": 0,
                        "speaker": "",
                        "text": title_text,
                        "snippet": title_text,
                        "occ": occ,
                        "score": 240 + occ * 30,
                    }
                )
                continue
            d = self.docs[did]
            ci = d[0]
            if ci >= len(meta) or not ok_chapter(ci):
                continue
            text = d[3]
            spk = self.speakers[d[2]] if d[2] < len(self.speakers) else ""
            occ = self._lower[did].count(qn)
            spk_hit = bool(spk) and qn in spk.lower()
            if not occ and not spk_hit:
                continue
            exact += 1
            snippet, at = self._snippet(text, qn)
            c = meta[ci]
            density = occ / max(len(text), 1)
            score = occ * 12 + density * 260 + (70 if spk_hit else 0)
            push(
                {
                    "kind": "line",
                    "chapterId": c[0],
                    "title": c[1],
                    "chapter": c[2],
                    "category": c[3],
                    "tag": c[4],
                    "dubbed": c[0] in audio, "audioStatus": audio.get(c[0]),
                    "langs": c[5] or [],
                    "line": d[1],
                    "speaker": spk,
                    "text": text,
                    "snippet": snippet,
                    "matchAt": at,
                    "occ": occ,
                    "speakerHit": spk_hit,
                    "score": round(score, 2),
                }
            )

        # 精确子串一条都没有 → 松散匹配（字与字之间允许少量间隔）
        fuzzy = exact == 0
        if fuzzy:
            pat = loose_pattern(qn)
            if pat is not None:
                for did in cand:
                    if did >= self.n_docs:
                        continue
                    d = self.docs[did]
                    ci = d[0]
                    if ci >= len(meta) or not ok_chapter(ci):
                        continue
                    low = self._lower[did]
                    m = pat.search(low)
                    if not m:
                        continue
                    text = d[3]
                    span = max(1, m.end() - m.start())
                    occ = len(pat.findall(low))
                    start = max(0, m.start() - 24)
                    end = min(len(text), m.end() + 24)
                    snippet = ("…" if start > 0 else "") + text[start:end] + (
                        "…" if end < len(text) else ""
                    )
                    spk = self.speakers[d[2]] if d[2] < len(self.speakers) else ""
                    c = meta[ci]
                    score = 46 + (len(qn) / span) * 110 + occ * 4
                    push(
                        {
                            "kind": "line",
                            "chapterId": c[0],
                            "title": c[1],
                            "chapter": c[2],
                            "category": c[3],
                            "tag": c[4],
                            "dubbed": c[0] in audio, "audioStatus": audio.get(c[0]),
                            "langs": c[5] or [],
                            "line": d[1],
                            "speaker": spk,
                            "text": text,
                            "snippet": snippet,
                            "occ": occ,
                            "speakerHit": False,
                            "fuzzy": True,
                            "score": round(score, 2),
                        }
                    )

        hits.sort(key=lambda r: (-r["score"], r["chapterId"], r["line"]))
        out: list[dict] = []
        per: dict[str, int] = defaultdict(int)
        titles = 0
        title_cap = max(4, min(10, limit // 5 or 4))
        for h in hits:
            if h["kind"] == "title":
                if titles >= title_cap:
                    continue
                titles += 1
            if per[h["chapterId"]] >= per_chapter:
                continue
            per[h["chapterId"]] += 1
            out.append(h)
            if len(out) >= limit:
                break

        # 拼音兜底建议：字面命中很少（或调用方强制要求）时才跑，
        # 正常查询完全不碰它，保证排序 / 延迟和以前一致。
        suggest: list[dict] = []
        if pinyin is not False and (pinyin is True or len(hits) < 5):
            suggest = pinyin_lookup(q, limit=8)

        return {
            "q": q,
            "results": out,
            "suggest": suggest,
            "matched": len(hits),
            "exact": not fuzzy,
            "fuzzy": fuzzy,
            "truncated": len(out) >= limit,
            "tookMs": round((time.time() - t0) * 1000, 1),
            "stats": self.stats,
            "filters": {
                "category": sorted(cats),
                "dubbed": dubbed,
                "lang": lang,
            },
        }

    def info(self) -> dict:
        return {
            "builtAt": self.built_at,
            "version": self.version,
            "stats": self.stats,
            "path": str(self.path),
            "loaded": True,
        }


# ---------------------------------------------------------------- 自动构建
class IndexBuilding(RuntimeError):
    """索引正在后台构建 —— 不是错误，调用方应回 building 状态而不是 503。"""

    def __init__(self, state: dict | None = None):
        self.state = state or {}
        super().__init__(self.state.get("progress") or "索引构建中")


class IndexNotReady(RuntimeError):
    """索引不可用（缺失 / 版本不符 / 上次构建失败）。"""

    def __init__(self, state: dict | None = None):
        self.state = state or {}
        super().__init__(self.state.get("error") or "索引未就绪")


_BUILD_LOCK = threading.Lock()
_BUILD: dict = {
    "building": False,
    "progress": "",
    "percent": 0,
    "done": 0,
    "total": 0,
    "docs": 0,
    "startedAt": None,
    "finishedAt": None,
    "seconds": None,
    "error": None,
    "reason": None,
}
_BUILD_THREAD: threading.Thread | None = None
_SEARCHER: Searcher | None = None
_LOAD_LOCK = threading.Lock()
_LOAD_ERROR: str | None = None
_FRESH_CACHE: dict = {"at": 0.0, "value": None}
_FRESH_TTL = 1.5


def _iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)) if ts else None


def scan_inputs() -> dict:
    """输入侧快照：章节/演出 json 数量 + 最新 mtime（只 stat，不读内容）。"""
    n = 0
    newest = 0.0
    for d in (config.SCENE, config.MEDIA):
        if not d.is_dir():
            continue
        try:
            with os.scandir(d) as it:
                for ent in it:
                    if not ent.name.endswith(".json"):
                        continue
                    try:
                        st = ent.stat()
                    except OSError:
                        continue
                    n += 1
                    if st.st_mtime > newest:
                        newest = st.st_mtime
        except OSError:
            continue
    return {"files": n, "newest": round(newest, 3)}


def read_meta() -> dict:
    try:
        d = json.loads(META_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def write_meta(stats: dict, inputs: dict, lang: str = "zh") -> None:
    try:
        st = INDEX_PATH.stat()
        meta = {
            "version": INDEX_VERSION,
            "builtAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "lang": lang,
            "stats": stats,
            "inputFiles": int(inputs.get("files") or 0),
            "newestInput": float(inputs.get("newest") or 0),
            "indexMtime": st.st_mtime,
            "bytes": st.st_size,
        }
        tmp = META_PATH.with_name(META_PATH.name + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        tmp.replace(META_PATH)
    except Exception:  # noqa: BLE001
        pass


def _freshness_uncached() -> dict:
    if not INDEX_PATH.is_file() and not LEGACY_PATH.is_file():
        return {"fresh": False, "reason": "missing", "detail": "还没有索引文件"}
    meta = read_meta()
    if not meta:
        return {"fresh": False, "reason": "no-meta", "detail": "索引缺少元信息（旧版本构建）"}
    if meta.get("version") != INDEX_VERSION:
        return {
            "fresh": False,
            "reason": "version",
            "detail": f"索引版本 {meta.get('version')} ≠ 代码 {INDEX_VERSION}",
        }
    try:
        if INDEX_PATH.is_file() and abs(
            INDEX_PATH.stat().st_mtime - float(meta.get("indexMtime") or 0)
        ) > 1.0:
            return {"fresh": False, "reason": "no-meta", "detail": "索引被替换但元信息没更新"}
    except OSError:
        pass
    inp = scan_inputs()
    was = int(meta.get("inputFiles") or 0)
    if was and inp["files"] != was:
        return {
            "fresh": False,
            "reason": "inputs-changed",
            "detail": f"章节/演出文件数 {was} → {inp['files']}",
        }
    newest = float(meta.get("newestInput") or 0)
    if newest and inp["newest"] > newest + 1.0:
        return {
            "fresh": False,
            "reason": "inputs-changed",
            "detail": "data/library 里有比索引更新的章节",
        }
    return {"fresh": True, "reason": "fresh", "detail": str(meta.get("builtAt") or "")}


def freshness(refresh: bool = False) -> dict:
    """索引是否新鲜。reason: fresh / missing / no-meta / version / inputs-changed。"""
    now = time.time()
    if (
        not refresh
        and _FRESH_CACHE["value"] is not None
        and now - _FRESH_CACHE["at"] < _FRESH_TTL
    ):
        return _FRESH_CACHE["value"]
    out = _freshness_uncached()
    _FRESH_CACHE["at"] = now
    _FRESH_CACHE["value"] = out
    return out


def build_state() -> dict:
    with _BUILD_LOCK:
        return dict(_BUILD)


def ensure_ready_async(force: bool = False, reason: str | None = None) -> dict:
    """幂等：索引可用就什么都不做，不可用就起后台线程重建（不阻塞请求）。"""
    global _BUILD_THREAD
    with _BUILD_LOCK:
        if _BUILD["building"]:
            return {"started": False, "building": True, **_BUILD}
        if not force:
            f = freshness(refresh=True)
            if f["fresh"]:
                return {
                    "started": False,
                    "building": False,
                    "fresh": True,
                    "detail": f["detail"],
                }
            reason = reason or f["detail"]
        _BUILD.update(
            building=True,
            progress="准备构建索引…",
            percent=0,
            done=0,
            total=0,
            docs=0,
            startedAt=time.time(),
            finishedAt=None,
            seconds=None,
            error=None,
            reason=reason or "手动重建",
        )
    t = threading.Thread(target=_build_worker, name="ts-search-build", daemon=True)
    _BUILD_THREAD = t
    t.start()
    print(f"[search] 后台构建索引（原因：{reason or '手动重建'}）", flush=True)
    return {"started": True, "building": True, **_BUILD}


def _build_worker() -> None:
    global _SEARCHER, _LOAD_ERROR
    started = time.time()

    def on_progress(done: int, total: int, docs: int, _secs: float) -> None:
        pct = int(round(done * 100.0 / max(total, 1)))
        with _BUILD_LOCK:
            _BUILD.update(
                done=done,
                total=total,
                docs=docs,
                percent=min(pct, 99),
                progress=f"已处理 {done}/{total} 章",
            )

    try:
        stats = build_index("zh", progress=(lambda *_: None), on_progress=on_progress)
        with _BUILD_LOCK:
            _BUILD.update(
                building=False,
                progress="索引已就绪",
                percent=100,
                done=int(stats.get("chapters") or 0),
                total=int(stats.get("chapters") or 0),
                docs=int(stats.get("docs") or 0),
                finishedAt=time.time(),
                seconds=round(time.time() - started, 1),
                error=None,
            )
        _SEARCHER = None  # 下次查询重新加载新索引
        _LOAD_ERROR = None
        _FRESH_CACHE["value"] = None
        print(
            f"[search] 索引自动构建完成：{stats.get('chapters')} 章 / "
            f"{stats.get('docs')} 句 / {stats.get('mb')} MB / {stats.get('buildSeconds')}s",
            flush=True,
        )
    except Exception as e:  # noqa: BLE001
        with _BUILD_LOCK:
            _BUILD.update(
                building=False,
                progress="构建失败",
                finishedAt=time.time(),
                error=f"{type(e).__name__}: {e}",
                percent=0,
            )
        print(f"[search] 索引自动构建失败：{e!r}", flush=True)


def index_path() -> Path:
    return INDEX_PATH


def _load_index(force: bool = False) -> Searcher:
    global _SEARCHER, _LOAD_ERROR
    st = build_state()
    if st["building"] and not force:
        raise IndexBuilding(st)
    path = INDEX_PATH if INDEX_PATH.is_file() else LEGACY_PATH
    if not path.is_file():
        _LOAD_ERROR = "搜索索引还没生成（后台会自动构建）"
        raise IndexNotReady(search_status())
    t0 = time.time()
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    if raw.get("version") != INDEX_VERSION:
        _LOAD_ERROR = (
            f"索引版本 {raw.get('version')} 与代码 {INDEX_VERSION} 不一致（后台会自动重建）"
        )
        raise IndexNotReady(search_status())
    _SEARCHER = Searcher(raw, path)
    _SEARCHER.stats = dict(_SEARCHER.stats or {})
    _SEARCHER.stats["loadSeconds"] = round(time.time() - t0, 2)
    _LOAD_ERROR = None
    return _SEARCHER


def invalidate_indexes() -> None:
    """准备页的子进程重建索引后，下次查询重新读盘。"""
    global _SEARCHER, _LOAD_ERROR, _PINYIN_INDEX, _PINYIN_ERROR
    with _LOAD_LOCK:
        _SEARCHER = _LOAD_ERROR = None
        _FRESH_CACHE.update(at=0.0, value=None)
    with _PINYIN_LOCK:
        _PINYIN_INDEX = _PINYIN_ERROR = None


def get_searcher(force: bool = False) -> Searcher:
    """线程安全地加载索引（首次调用约 1–3 秒）。

    构建中 → 抛 IndexBuilding；缺失 / 版本不符 → 抛 IndexNotReady
    （app 层接到这两种异常都会回 ``building: true`` 并顺手触发后台构建）。
    """
    if _SEARCHER is not None and not force:
        return _SEARCHER
    with _LOAD_LOCK:
        if _SEARCHER is not None and not force:
            return _SEARCHER
        return _load_index(force)


def search_status() -> dict:
    """给 GET /api/search/status —— 前端据此决定「进度条 / 结果 / 错误态」。"""
    st = build_state()
    path = INDEX_PATH if INDEX_PATH.is_file() else LEGACY_PATH
    has_index = path.is_file()
    f = {"fresh": False, "reason": "missing", "detail": ""} if not has_index else freshness()
    meta = read_meta()
    stats = meta.get("stats") or {}
    if not stats and _SEARCHER is not None:
        stats = _SEARCHER.stats or {}
    ready = bool(has_index and f["fresh"] and not st["building"])
    built_at = meta.get("builtAt") or (
        _SEARCHER.built_at if _SEARCHER is not None else None
    )
    size = 0
    mtime = None
    if has_index:
        try:
            stt = path.stat()
            size, mtime = stt.st_size, _iso(stt.st_mtime)
        except OSError:
            has_index = False
    return {
        "ready": ready,
        "building": bool(st["building"]),
        "progress": st["progress"] or ("索引已就绪" if ready else ""),
        "percent": int(st["percent"] or 0),
        "done": int(st["done"] or 0),
        "total": int(st["total"] or 0),
        "docs": int(stats.get("docs") or 0),
        "chapters": int(stats.get("chapters") or 0),
        "builtAt": built_at,
        "startedAt": _iso(st["startedAt"]),
        "finishedAt": _iso(st["finishedAt"]),
        "seconds": st["seconds"],
        "error": st["error"],
        "reason": None if ready else (f["reason"] or "missing"),
        "detail": None if ready else (st["error"] or f["detail"] or "索引未就绪"),
        "path": str(path),
        "loaded": _SEARCHER is not None,
        "bytes": size,
        "mb": round(size / 1024 / 1024, 1) if size else 0,
        "mtime": mtime,
        # 拼音建议索引（独立小索引；缺失只影响「你说的可能是」，不影响主搜索）
        "pinyin": pinyin_index_info(),
        # 兼容旧前端 / 旧调用方
        "info": _SEARCHER.info() if _SEARCHER is not None else None,
    }


def search(*args, **kwargs) -> dict:
    return get_searcher().search(*args, **kwargs)
