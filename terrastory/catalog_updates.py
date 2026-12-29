"""Offline catalog seed and non-blocking, read-only checks for new chapters."""
from __future__ import annotations

from functools import lru_cache
import gzip
import json
import os
from pathlib import Path
import re
import threading
import time

from . import config, library

SNAPSHOT = Path(__file__).with_name("catalog-lite.json.gz")
_MAX = 12 * 1024 * 1024
_FIELDS = {"id", "tag", "chapterTitle", "categoryTitle", "groupId", "navigation",
           "sequencePosition", "sequenceTotal", "chapterMissingCount", "entryNodeId",
           "contentKind", "operatorId", "sourceOrder"}
_FIELDS.update(f"{key}_{lang}" for key in ("chapterTitle", "title") for lang in ("zh", "tw", "en", "ko", "ja"))


def published_at(value) -> int:
    """国服剧情首发的 Unix 秒。过滤回顾表中的 -1、0、毫秒及其他无效值。"""
    return value if type(value) is int and 1546300800 <= value < 4102444800 else 0


def publication_times(rows) -> dict[str, int]:
    """旧目录按组从发行快照补全日期。只读，不联网，不使用下载时间。"""
    dates = {r["groupId"]: stamp for r in rows if r.get("groupId")
             and (stamp := published_at(r.get("publishedAt")))}
    missing = {r.get("groupId") for r in rows
               if r.get("categoryTitle") in ("活动剧情", "故事集")} - dates.keys()
    if missing and (seed := snapshot()):
        for row in seed["rows"]:
            if row["groupId"] in missing and (stamp := published_at(row.get("publishedAt"))):
                dates[row["groupId"]] = stamp
    return dates


def carry_dates(rows, previous) -> None:
    """多语源没有日期。全库同步或单独更新时复用之前取得的国服日期。"""
    dates = publication_times([*previous, *rows])
    for row in rows:
        if row.get("groupId") in dates:
            row["publishedAt"] = dates[row["groupId"]]


def _summary(row):
    out = {key: value for key, value in row.items() if key in _FIELDS
           and (type(value) is int or isinstance(value, str) and len(value) <= 512)}
    out["availableLanguages"] = [v for v in row.get("availableLanguages", [])
                                 if v in ("zh", "tw", "en", "ja", "ko")]
    if stamp := published_at(row.get("publishedAt")):
        out["publishedAt"] = stamp
    if not all(out.get(k) for k in ("id", "groupId", "categoryTitle", "chapterTitle")):
        raise ValueError("快照缺少目录字段")
    return out


def _validate(obj):
    if not isinstance(obj, dict) or set(obj) != {"rows", "paths", "date", "bundle"}:
        raise ValueError("快照结构错误")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", obj["date"]):
        raise ValueError("快照时间错误")
    if not re.fullmatch(r"/assets/index-[\w-]+\.js", obj["bundle"]):
        raise ValueError("快照来源错误")
    rows = library.parse_catalog(json.dumps(obj["rows"]).encode())
    paths = obj["paths"]
    if not rows or not isinstance(paths, dict) or set(paths) != {r["id"] for r in rows}:
        raise ValueError("快照索引不完整")
    for row in rows:
        if _summary(row) != row:
            raise ValueError("快照只能包含目录元数据")
        group, path = paths[row["id"]]
        if group not in ("reader", "roguelike", "module", "profile") or not re.fullmatch(
                r"/assets/[\w.-]+\.(?:json|js)", path):
            raise ValueError("分片地址无效")
    return obj


def make_snapshot(directory: Path, *, review: Path | None = None) -> bytes:
    """Export only whitelisted navigation fields. Never traverse user media or scene files."""
    meta = json.loads((directory / "_meta.json").read_bytes())
    rows = library.parse_catalog((directory / "catalog.json").read_bytes())
    if meta.get("catalog_entries") != len(rows):
        raise ValueError("目录数量与清单不一致")
    if review is not None:
        groups = json.loads(review.read_bytes())
        if not isinstance(groups, dict) or not groups:
            raise ValueError("国服剧情回顾表格式错误")
        matched = 0
        for row in rows:
            group = groups.get(row.get("groupId"))
            if (isinstance(group, dict) and group.get("id") == row.get("groupId")
                    and row.get("categoryTitle") in ("活动剧情", "故事集")
                    and (stamp := published_at(group.get("startTime")))):
                row["publishedAt"] = stamp
                matched += 1
        if not matched:
            raise ValueError("剧情回顾表没有与目录匹配的开放时间")
    obj = _validate({"rows": [_summary(row) for row in rows],
                     "paths": json.loads((directory / "_reading_paths.json").read_bytes()),
                     "date": meta["fetched_at"], "bundle": meta["bundle"]})
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > _MAX:
        raise ValueError("目录快照过大")
    return gzip.compress(raw, mtime=0)


@lru_cache(maxsize=2)
def _read(path: Path, _size: int, _stamp: int):
    with gzip.open(path, "rb") as f:
        raw = f.read(_MAX + 1)
    if len(raw) > _MAX:
        raise ValueError("目录快照过大")
    return _validate(json.loads(raw))


def snapshot():
    try:
        st = SNAPSHOT.stat()
        return _read(SNAPSHOT, st.st_size, st.st_mtime_ns)
    except (ValueError, TypeError, OSError, EOFError, KeyError, RecursionError, AttributeError):
        return None


def info():
    seed = snapshot()
    try:
        count = len(library.catalog_rows())
    except (ValueError, OSError, RecursionError):
        count = 0
    try:
        meta = json.loads((config.LIBRARY / "_meta.json").read_bytes())
        if not count or not isinstance(meta, dict) or meta.get("catalog_entries") != count:
            meta = {}
    except (ValueError, OSError, RecursionError):
        meta = {}
    source = meta.get("source", "terra" if meta.get("bundle") else "local")
    return {"builtIn": source == "snapshot", "source": source, "count": count,
            "updatedAt": meta.get("fetched_at", ""),
            "snapshotAt": seed["date"] if seed else "",
            "snapshotCount": len(seed["rows"]) if seed else 0}


def install():
    """Caller holds the download lock. A local catalog always takes priority."""
    from pipeline.fetch_library import dump, write
    if library.has_catalog():
        return info()
    seed = snapshot()
    if not seed:
        raise ValueError("内置目录不可用，请联网获取目录。")
    root = config.LIBRARY
    if (root / "catalog.json").exists():
        raise ValueError("本地目录需要修复，请联网更新目录。原有章节不会删除。")
    write(root / "_reading_paths.json", dump(seed["paths"]))
    write(root / "_meta.json", dump({"fetched_at": seed["date"], "bundle": seed["bundle"],
                                     "source": "snapshot", "catalog_entries": len(seed["rows"])}))
    write(root / "catalog.json", dump(seed["rows"]))
    library.invalidate_library()
    return info()


_lock = threading.Lock()
_last = {}


def invalidate():
    with _lock:
        _last.clear()


def _worker(key, old):
    from pipeline import fetch_library
    try:
        result = fetch_library.check_updates(old)
        result.update(status="done")
        ttl = 6 * 3600
    except Exception:
        result = dict(status="failed", available=False, added=0,
                      hint="暂时连不上剧情源，已保留本机目录。可在下载管理中重试。")
        ttl = 300
    with _lock:
        if _last.get("key") == key:
            _last.update(result=result, until=time.monotonic() + ttl)


def check():
    local = info()
    idle = dict(status="done", available=False, added=0, hint="")
    if not local["count"] or os.getenv("TS_DISABLE_CATALOG_CHECK") == "1":
        return {**idle, "catalog": local}
    try:
        st = (config.LIBRARY / "catalog.json").stat()
        key = (config.LIBRARY, st.st_mtime_ns, st.st_size)
        rows = library.catalog_rows()
    except (OSError, ValueError):
        return {**idle, "catalog": local}
    with _lock:
        if _last.get("key") != key or _last.get("until", 0) < time.monotonic():
            _last.update(key=key, until=time.monotonic() + 180,
                         result={**idle, "status": "checking"})
            threading.Thread(target=_worker, args=(key, rows), daemon=True).start()
        return {**_last["result"], "catalog": local}
