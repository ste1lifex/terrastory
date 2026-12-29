"""中文剧情备用源。只读原始剧本并生成与本地阅读器兼容的数据，由调用者原子落盘。"""
from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from urllib.parse import urlsplit

import requests

from pipeline import prts_script
from terrastory import config

# 两份独立维护的数据，各有 CDN 和仓库原始文件入口。路径全部来自公开目录。
SOURCES = (
    "https://cdn.jsdelivr.net/gh/ArknightsAssets/ArknightsGamedata@master/cn/gamedata/story/",
    "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/zh_CN/gamedata/story/",
    "https://cdn.jsdelivr.net/gh/Kengxxiao/ArknightsGameData@master/zh_CN/gamedata/story/",
    "https://raw.githubusercontent.com/ArknightsAssets/ArknightsGamedata/master/cn/gamedata/story/",
)
_MAX_SCRIPT = 2 * 1024 * 1024
_ASSET = re.compile(r"(?:activities|obt)(?:/[a-zA-Z0-9_-]+)+")
_OLD_LAYOUTS = (
    (r"ak_activities_act19side_level_(act19side_sub-1-[12])", r"activities/act19side/level/\1"),
    (r"ak_activities_(.+?)_((?:level|ui)_.+)", r"activities/\1/\2"),
    (r"ak_obt_(main|memory)_(.+)", r"obt/\1/\2"),
    (r"ak_obt_guide_(beg|end)_(.+)", r"obt/guide/\1/\2"),
    (r"ak_obt_roguelike_(ro\d+)_(.+)", r"obt/roguelike/\1/\2"),
)


def asset_for(row: dict) -> str:
    """先认 story_review_table 中的路径。旧目录只为已知路径格式还原斜线。"""
    sid = row.get("id")
    if not isinstance(sid, str) or not re.fullmatch(r"ak_[a-zA-Z0-9_-]{1,180}", sid):
        return ""
    path = row.get("scriptAsset")
    if path is None:
        for pattern, replacement in _OLD_LAYOUTS:
            if m := re.fullmatch(pattern, sid):
                path = m.expand(replacement)
                break
    if not isinstance(path, str):
        return ""
    path = path.lower().removesuffix(".txt")
    if not _ASSET.fullmatch(path) or ("ak_" + path.replace("/", "_")).lower() != sid.lower():
        return ""
    if any(re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", s, re.I) for s in path.split("/")):
        return ""
    return path


def _validate(text: str) -> None:
    if (not isinstance(text, str) or len(text) > _MAX_SCRIPT or "\x00" in text
            or not re.match(r"^\s*\[header(?:\s*\(|\])", text, re.I)
            or re.search(r"<(?:!doctype|html|script|iframe)\b", text, re.I)):
        raise ValueError("响应不是有效的中文剧情剧本")


def load_script(row: dict) -> str:
    asset = asset_for(row)
    if not asset:
        raise ValueError("此章节没有可用的中文剧本路径")
    errors = []
    for prefix in SOURCES:
        host = urlsplit(prefix).hostname
        try:
            start = time.monotonic()
            with requests.get(prefix + asset + ".txt", stream=True, timeout=(3, 7), allow_redirects=False,
                              headers={"User-Agent": "TerraStory/0.2"}) as response:
                response.raise_for_status()
                if (response.status_code != 200 or not response.url.startswith("https://")
                        or int(response.headers.get("Content-Length", "0")) > _MAX_SCRIPT
                        or "html" in response.headers.get("Content-Type", "").lower()):
                    raise ValueError("响应不完整、类型错误或文件过大")
                body = bytearray()
                for chunk in response.iter_content(65536):
                    body.extend(chunk)
                    if len(body) > _MAX_SCRIPT or time.monotonic() - start > 15:
                        raise ValueError("文件过大或请求超时")
            text = body.decode("utf-8-sig")
            _validate(text)
            _cues(text)
            return text
        except (requests.RequestException, ValueError) as exc:
            errors.append(f"{host} {exc.__class__.__name__}")
    raise OSError("中文剧本备用源均不可用：" + "，".join(errors))


@lru_cache(maxsize=4)
def _cues(text: str) -> list[dict]:
    _validate(text)
    try:
        result = prts_script.parse_script_to_cues(text)["cues"]
        if not any(_text(c) for c in result):
            raise ValueError("剧本缺少有效正文")
        return result
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("剧本解析失败") from exc


def _text(cue: dict) -> tuple[str, str, str] | None:
    kind = cue["type"]
    if kind == "choice" and cue.get("options"):
        return kind, "", ""
    if kind in ("dialogue", "screen"):
        text, name = cue.get("zh"), cue.get("spk_zh")
    elif kind in ("multiline", "sticker"):
        text, name = cue.get("text"), cue.get("name")
        kind = "screen" if kind == "sticker" else "dialogue"
    else:
        return None
    if isinstance(text, str) and text.strip():
        return kind, text.strip(" \t").replace("\n", "\\n"), str(name or "").strip()
    return None


def _source(asset: str, index: int) -> dict:
    return {"asset": asset, "sourceIndex": index, "nodeId": index + 1, "languageSlots": {"zh": index}}


def fetch_record(row: dict, script: str | None = None) -> dict:
    """不补译文，不把目录中列出的其他语言当成已经下载。"""
    asset = asset_for(row)
    if not asset:
        raise ValueError("章节编号与剧本路径不符")
    cues = _cues(script if script is not None else load_script(row))
    lines, nodes = [], []
    choice = None
    refs = None
    for cue in cues:
        if cue["type"] == "branch":
            refs = {part.strip() for v in cue.get("references") or [] for part in v.split(";")}
        value = _text(cue)
        if not value:
            continue
        kind, text, name = value
        index = cue["lineNumber"] - 1
        nid = index + 1
        uid = f"{row['id']}:{nid}"
        line = {"id": uid, "nodeId": nid, "type": kind, "zh": text, "spk_zh": name,
                "source": _source(asset, index)}
        if nodes and lines[-1]["type"] != "choice":
            nodes[-1]["edges"].append({"target": nid, "label": ""})
        if choice:
            # 阅读页按 option.target 定位。只有命中该条件的选项才取当前行作目标。
            for key, option in choice:
                if option["target"] is None and (not refs or key in refs):
                    option["target"] = nid
        if kind == "choice":
            refs, choice = None, []
            for n, opt in enumerate(cue["options"], 1):
                vals = cue.get("values") or []
                key = str(vals[n - 1]).removesuffix(".0") if n <= len(vals) else str(n)
                choice.append((key, {"id": f"{uid}-option-{n}", "target": None, "zh": opt["zh"]}))
            line["options"] = [opt for _, opt in choice]
        nodes.append({"id": nid, "sourceIndex": index, "mode": 0, "events": [uid], "edges": []})
        lines.append(line)
    for line, node in zip(lines, nodes):
        if line["type"] == "choice":
            node["edges"] = [{"target": opt["target"], "label": opt["zh"]}
                             for opt in line["options"] if opt["target"] is not None]
    return {**row, "scriptAsset": asset, "sourceProvider": "gamedata", "availableLanguages": ["zh"],
            "entryNodeId": lines[0]["nodeId"], "lines": lines, "nodes": nodes, "unreachableNodeIds": []}


def _music_paths() -> dict:
    try:
        assets = json.loads((config.DATA / "assets/manifest.json").read_bytes())["assets"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    out = {}
    if isinstance(assets, dict):
        for path, item in assets.items():
            if re.fullmatch(r"audio/music/[\w/-]+\.mp3", path) and isinstance(item, dict):
                for label in (path.rsplit("/", 1)[-1][:-4], item.get("key")):
                    if isinstance(label, str):
                        out[label.lstrip("$").lower()] = "assets/" + path
    return out


def build_media(row: dict, script: str, scene: dict | None = None) -> dict:
    """模拟器仍直接播放原始剧本。按物理行号关联阅读页的立绘、插图和音乐。"""
    if scene is None:
        scene = fetch_record(row, script)
    sid = row["id"]
    asset = asset_for(row)
    if not asset or scene.get("id") != sid:
        raise ValueError("演出和正文不属于同一章节")
    music = _music_paths()
    lines = []
    actors = {}
    focus = None
    for cue in _cues(script):
        kind = cue["type"]
        if kind not in {"slot", "actors", "image", "image-tween", "background", "music", "cg-clear"}:
            continue
        index = cue["lineNumber"] - 1
        media = {k: v for k, v in cue.items() if k not in ("raw", "index", "lineNumber", "command")}
        if kind in ("background", "image"):
            resource = cue.get("resource")
            if resource:
                if not re.fullmatch(r"[\w-]+", resource):
                    continue
                folder = "backgrounds" if kind == "background" else "images"
                media["resource"] = f"assets/avg/{folder}/{resource.lower()}.png"
            elif kind == "image":
                media = {"type": "cg-clear"}
        elif kind == "music":
            for key in ("intro", "loop"):
                media[key] = music.get(str(cue.get(key) or "").lstrip("$").lower())
        lines.append({"id": f"{sid}:media{index+1}", "nodeId": index + 1, "type": "media",
                      "source": _source(asset, index), "media": media})
    lines.extend(dict(line) for line in scene["lines"])
    lines.sort(key=lambda l: (l.get("source") or {}).get("sourceIndex", 0))
    for line in lines:
        media = line.get("media") or {}
        if media.get("type") in ("slot", "actors"):
            focus = media.get("focus")
            if media["type"] == "actors" or media.get("clear_all"):
                actors.clear()
            if media.get("slot"):
                actors.pop(media["slot"], None)
            for actor in media.get("actors") or []:
                if actor.get("id"):
                    actors[actor.get("slot")] = actor["id"]
        elif line.get("type") == "dialogue" and line.get("spk_zh") and not line.get("speakerArt"):
            slots = focus if isinstance(focus, list) and focus else list(actors)
            if len(slots) == 1 and slots[0] in actors:
                line["speakerArt"] = actors[slots[0]]
    graph = {"id": sid, "entryNodeId": scene.get("entryNodeId"), "lines": lines,
             "nodes": scene.get("nodes", [])}
    return {"graph": graph, "resources": {}, "sourceProvider": "gamedata"}
