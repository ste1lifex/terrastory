"""从国服剧情回顾表增补中文章节。只返回目录，不在这里改动用户的文件。"""
from __future__ import annotations

from collections import defaultdict
import json
import re
import time
from urllib.parse import urlsplit

import requests

from terrastory.catalog_updates import published_at

_BASES = (
    "https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master/cn/gamedata/excel/",
    "https://cdn.jsdelivr.net/gh/Kengxxiao/ArknightsGameData@master/zh_CN/gamedata/excel/",
)
_LIMIT = 6 * 1024 * 1024
_CATEGORIES = {
    "MAINLINE": ("主线剧情", ("obt/main/", "obt/guide/")),
    "ACTIVITY": ("活动剧情", ("activities/",)),
    "MINI_ACTIVITY": ("故事集", ("activities/",)),
    "NONE": ("干员密录", ("obt/memory/",)),
}
_ASSET = re.compile(r"(?:activities|obt)(?:/[a-zA-Z0-9_-]+){2,6}")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.I)


def _table(url: str, deadline: float) -> dict:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("目录下载超时")
    with requests.get(url, timeout=(min(3, left), min(5, left)), stream=True,
                      allow_redirects=False, headers={"User-Agent": "TerraStory/0.2.1"}) as response:
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        if int(response.headers.get("Content-Length", 0)) > _LIMIT:
            raise ValueError("目录表过大")
        data = bytearray()
        for chunk in response.iter_content(64 * 1024):
            if time.monotonic() > deadline:
                raise TimeoutError("目录下载超时")
            if len(data) + len(chunk) > _LIMIT:
                raise ValueError("目录表过大")
            data.extend(chunk)
    table = json.loads(data)
    if not isinstance(table, dict) or not table:
        raise ValueError("目录表格式错误")
    return table


def _label(text) -> str:
    if not isinstance(text, str) or len(text) > 180 or re.search(r"[\x00-\x1f<>]", text):
        return ""
    return text.strip()


def _review_rows(review: dict) -> list[dict]:
    """只使用回顾中带有实际剧本路径的节点。关卡 ID 不一定等于剧本路径。"""
    groups = []
    seen = set()
    for gid, group in review.items():
        if not isinstance(group, dict) or not isinstance(group.get("entryType"), str):
            raise ValueError("无效的剧情回顾表")
        kind = group["entryType"]
        if kind not in _CATEGORIES:
            continue
        title = _label(group.get("name"))
        items = group.get("infoUnlockDatas")
        if (not isinstance(gid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", gid)
                or group.get("id") != gid or not title or not isinstance(items, list)):
            raise ValueError("无效的剧情分组")
        category, prefixes = _CATEGORIES[kind]
        start = group.get("startTime")
        chapters = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("无效的剧情章节")
            path = item.get("storyTxt")
            name = _label(item.get("storyName"))
            if (not name or not isinstance(path, str) or len(path) > 155
                    or not path.startswith(prefixes) or not _ASSET.fullmatch(path)
                    or any(_RESERVED.fullmatch(part) for part in path.split("/"))
                    or item.get("storyGroup") != gid or type(item.get("storySort")) is not int):
                continue
            sid = "ak_" + path.replace("/", "_")
            if sid in seen:
                raise ValueError("剧情回顾表包含重复的章节编号")
            seen.add(sid)
            code = _label(item.get("storyCode"))
            tag = _label(item.get("avgTag"))
            chapters.append((item["storySort"], {
                "id": sid, "scriptAsset": path, "sourceProvider": "gamedata",
                "categoryTitle": category, "groupId": gid,
                "title_zh": name, "chapterTitle": title, "chapterTitle_zh": title,
                "availableLanguages": ["zh"], "navigation": "sequential",
                "tag": " · ".join(s for s in (code, tag) if s),
            }))
        if chapters:
            groups.append((start if type(start) is int else 0, chapters))
    if not groups:
        raise ValueError("回顾表中未找到可用的剧情脚本")
    # 更新目录时保留原有分组的相对顺序，同批新活动按开放时间排列。
    rows = []
    for start, chapters in sorted(groups, key=lambda pair: pair[0]):
        for _, row in sorted(chapters, key=lambda pair: pair[0]):
            if published_at(start):
                row["publishedAt"] = start
            rows.append(row)
    return rows


def _merge(old: list[dict], rows: list[dict], scripts: dict) -> list[dict]:
    by_id = {row["id"]: row for row in old}
    if len(by_id) != len(old):
        raise ValueError("本地目录含重复章节")
    grouped = defaultdict(list)
    for row in rows:
        if row["id"] not in by_id:
            # story_table 还包括大量仅用于引导/视频的触发点，必须与回顾表相交。
            asset = row["scriptAsset"]
            ref = scripts.get(asset)
            if (not isinstance(ref, dict) or ref.get("id") != asset or ref.get("disabled") is not False):
                continue
        grouped[row["groupId"]].append(row)
    if not grouped:
        raise ValueError("剧情回顾表与剧本索引不匹配")

    result = [dict(row) for row in old]
    current = {row["id"]: row for row in result}
    old_groups = defaultdict(list)
    for row in result:
        old_groups[row.get("groupId")].append(row)
    for gid, sequence in grouped.items():
        prior = old_groups[gid]
        ids = {row["id"] for row in sequence}
        # 新章节若插入已存在的故事，保持其他语言与本地记录，只调整该故事的序号。
        extra = [row for row in sequence if row["id"] not in by_id]
        if extra and prior and any(row["id"] not in ids for row in prior):
            # 上游短时间只列了部分章节。保留缺项原来的顺序，将新章追加到末尾。
            matched = {row["id"]: row for row in sequence}
            sequence = [matched.get(row["id"], row) for row in prior] + extra
        for pos, row in enumerate(sequence):
            entry = current.get(row["id"])
            if entry is None:
                entry = dict(row)
                if entry["categoryTitle"] == "干员密录":
                    entry["tag"] = f"第{pos+1}节 · {entry['tag'] or '幕间'}"
                result.append(entry)
            elif row.get("scriptAsset"):
                entry.setdefault("scriptAsset", row["scriptAsset"])
                if row.get("publishedAt"):
                    entry["publishedAt"] = row["publishedAt"]
            if extra:
                entry["sequencePosition"] = pos
                entry["sequenceTotal"] = len(sequence)
    return result


def merged_catalog(old: list[dict]) -> tuple[list[dict], str]:
    """取可信域名的只读数据表。保留旧条目及翻译，返回增补后的目录和实际来源域名。"""
    errors = []
    known = {row["id"] for row in old}
    for base in _BASES:
        domain = urlsplit(base).hostname
        deadline = time.monotonic() + 10
        try:
            rows = _review_rows(_table(base + "story_review_table.json", deadline))
            # 没有新增时只下载一张表。
            scripts = (_table(base + "story_table.json", deadline)
                       if any(row["id"] not in known for row in rows) else {})
            return _merge(old, rows, scripts), domain
        except (requests.RequestException, OSError, ValueError, RecursionError) as exc:
            reason = (str(exc) if type(exc) is ValueError else type(exc).__name__)
            errors.append(f"{domain} {reason}")
    raise ValueError("备用剧情目录获取失败（" + "，".join(errors) + "）")
