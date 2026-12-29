"""镜像泰拉文库的剧情、干员资料、集成战略和演出分片。

python pipeline/fetch_library.py --what all
python pipeline/fetch_library.py --what roguelike
--library-dir 可指定独立的快照目录。目录校验失败或分片下载失败时不发布新目录。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terrastory import catalog_updates, config, library  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory/0.1"}
SITE = config.SITE
GROUPS = {"scenes": "reader", "profile": "profile", "module": "module", "roguelike": "roguelike"}
_LOCAL = threading.local()


def http_get(url: str, retries: int = 1, timeout: int = 12) -> bytes:
    if not hasattr(_LOCAL, "session"):
        _LOCAL.session = requests.Session()
    for attempt in range(retries):
        try:
            r = _LOCAL.session.get(url, headers=UA, timeout=(min(timeout, 5), timeout))
            r.raise_for_status()
            if not r.content or (r.content.lstrip().startswith(b"<") and not url.endswith("/")):
                raise requests.RequestException(f"空响应或 HTML 回退页: {url}")
            return r.content
        except (requests.RequestException, ValueError) as exc:
            if attempt + 1 == retries or getattr(getattr(exc, "response", None), "status_code", 0) == 404:
                raise
            time.sleep(1.5 * 2 ** attempt)


def parse_assets(js: str) -> dict[str, dict[str, str]]:
    """按资源组查表，避免把人物关系的 directory 误当成剧情目录。"""
    constants = dict(re.findall(r'([\w$]+)\s*=\s*[\x60"\'](/assets/[\w.-]+\.json)[\x60"\']', js))
    groups = defaultdict(dict)
    pairs = re.finditer(
        r'["\']\./(reader|profile|module|roguelike)-assets/([\w.-]+)\.json["\']\s*:\s*'
        r'(?:([\w$]+)|[\x60"\'](/assets/[\w.-]+\.json)[\x60"\']|'
        r'\(\)=>[^,]{0,100}?import\([\x60"\']\./([\w.-]+\.js)[\x60"\']\))', js)
    for item in pairs:
        g, key, name, direct, wrapper = item.groups()
        if key.startswith("search") or key == "unavailable":
            continue
        path = direct or ("/assets/" + wrapper if wrapper else constants.get(name))
        if path:
            groups[g][key] = path
    for g in GROUPS.values():
        if "directory" not in groups[g]:
            raise ValueError(f"上游格式变化，未解析到 {g} 目录，停止同步")
    return dict(groups)


def parse_bundle_index(*, need_media: bool = True) -> dict:
    html = http_get(SITE + "/").decode("utf-8")
    m = re.search(r'src=["\'](/assets/index-[\w-]+\.js)["\']', html)
    if not m:
        raise ValueError("找不到主 bundle")
    js = http_get(SITE + m[1]).decode("utf-8")
    files = {}
    if not need_media:
        return {"bundle": m[1], "groups": parse_assets(js), "media": files}
    for group, prefix in (("story-media", ""), ("integrated-strategy-media", "roguelike-")):
        match = re.search(r'(?<![\w-])(' + prefix + r'media-assets-[\w-]+\.js)', js)
        if not match:
            raise ValueError(f"未找到 {group} 资源索引")
        files[group] = "/assets/" + match[1]
    return {"bundle": m[1], "groups": parse_assets(js), "media": files}


def resolve(path: str) -> str:
    if path.endswith(".json"):
        return path
    wrapper = http_get(SITE + path).decode("utf-8")
    match = re.search(r'/assets/[\w.-]+\.json', wrapper)
    if not match:
        raise ValueError(f"无法解析 {path}")
    return match[0]


def read_catalog(groups: dict) -> tuple[list, dict, dict]:
    catalog, files, scenes = [], {}, defaultdict(list)
    seen = set()

    def get_directory(group):
        path = resolve(group["directory"])
        return path, http_get(SITE + path)

    # 四类目录并行读取，仍按服务端顺序校验、组合。
    with ThreadPoolExecutor(max_workers=4) as pool:
        directories = list(pool.map(get_directory, groups.values()))
    for (g, group), (path, raw) in zip(groups.items(), directories):
        entries = json.loads(raw)
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"空目录 {path}")
        for row in entries:
            sid = row["id"]
            key = "bundle-" + row["groupId"] if g == "roguelike" else sid
            if not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or sid in seen or key not in group:
                raise ValueError(f"无效、重复或缺正文的章节 {g}/{sid}")
            seen.add(sid)
            scenes[g, group[key]].append(sid)
        catalog.extend(entries)
        files[Path(path).name] = raw
        print(f"[{g}] {len(entries)} 条 {path}", flush=True)
    return catalog, files, scenes


def media_index(js: str) -> dict[str, str]:
    pairs = dict(re.findall(r'["\']?([\w-]+)["\']?\s*:\s*[\x60"\']([a-f0-9]{64})[\x60"\']', js))
    if not pairs:
        raise ValueError("演出资源索引为空")
    return pairs


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    temp.replace(path)


def dump(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _record(sid: str, data: dict, size: int, media: str = "") -> dict:
    """网络响应和断点复用共用结构检查。无对白的章节允许空行表。"""
    item = data.get("graph") if media and isinstance(data, dict) else data
    if (not isinstance(item, dict) or item.get("id") != sid or not isinstance(item.get("lines"), list)
            or not all(isinstance(line, dict) for line in item["lines"])):
        raise ValueError(f"{'演出' if media else '正文'}结构不符 {sid}")
    if media:
        return {"media": media, "mediaSize": size}
    for line in item["lines"]:
        source = line.get("source")
        asset = source.get("asset") if isinstance(source, dict) else None
        if isinstance(asset, str) and re.fullmatch(r"(?:activities|obt)/[\w-]+(?:/[\w-]+)*", asset):
            return {"size": size, "script": asset}
    return {"size": size, "script": ""}


def local_record(path: Path, sid: str, *, media: bool = False) -> dict | None:
    try:
        raw = path.read_bytes()
        return _record(sid, json.loads(raw), len(raw), path.name if media else "")
    except (OSError, ValueError, RecursionError):
        return None


def fetch_scenes(path: str, group: str, ids: list[str], dest: Path) -> dict:
    raw = http_get(SITE + resolve(path))
    data = json.loads(raw)
    records, bodies = {}, {}
    for sid in ids:
        item = data.get(sid) if group == "roguelike" else data
        bodies[sid] = dump(item) if group == "roguelike" else raw
        records[sid] = _record(sid, item, len(bodies[sid]))
    # 多章共用分片时，整份结构验证通过后才替换本地文件。
    for sid, body in bodies.items():
        write(dest / (sid + ".json"), body)
    return records


def fetch_media(path: str, sid: str, dest: Path) -> dict:
    raw = http_get(SITE + path)
    info = _record(sid, json.loads(raw), len(raw), dest.name)
    write(dest, raw)
    return {sid: info}


def finish_media(root: Path, active: dict[str, str]) -> None:
    """只在本批次成功后归档旧版，避免不同入口各取一个散列版本。"""
    previous = root / "_previous_media"
    for path in (root / "media").glob("*.json"):
        sid = path.stem.rsplit(".", 1)[0]
        if sid in active and path.name != active[sid]:
            previous.mkdir(exist_ok=True)
            path.replace(previous / path.name)


def add_illustrations(root: Path, catalog: list, records: dict) -> None:
    """集成战略的静态插画在 media 的末尾，用行 ID 关联到正文。"""
    for row in catalog:
        sid = row["id"]
        if row.get("contentKind") != "integrated-strategy" or not sid.startswith("is_"):
            continue
        scene = root / "scene" / (sid + ".json")
        media = next((root / "media").glob(sid + ".*.json"), None)
        if not media or not scene.is_file():
            continue
        graph = json.loads(media.read_bytes())["graph"]
        art = {}
        for cue in graph["lines"]:
            name = (cue.get("media") or {}).get("resource") or ""
            if isinstance(name, str) and re.fullmatch(r"images/[\w-]+", name):
                art[cue["id"].removesuffix(":static-art")] = name + ".png"
        data = json.loads(scene.read_bytes())
        seen = set()
        changed = False
        for line in data["lines"]:
            image = art.get(line["id"])
            if image and image not in seen:
                if line.get("illustration") != image:
                    line["illustration"] = image
                    changed = True
                seen.add(image)
            elif line.pop("illustration", None) is not None:
                changed = True
        if changed:
            body = dump(data)
            write(scene, body)
            records.setdefault(sid, {})["size"] = len(body)


def cached_paths(root: Path, selected: set[str]) -> dict:
    # 选一章时复用目录给出的对应分片，避免逐章重复下载四份多语目录。
    try:
        stored = json.loads((root / "_reading_paths.json").read_bytes())
        plan = defaultdict(list)
        for sid in selected:
            group, path = stored[sid]
            if group not in GROUPS.values() or not re.fullmatch(r"/assets/[\w.-]+\.(?:json|js)", path):
                return {}
            plan[group, path].append(sid)
        return dict(plan)
    except (KeyError, ValueError, TypeError, OSError):
        return {}


def _backup_damaged(path: Path, raw: bytes | None) -> None:
    """仅在替换损坏的元数据之前备份。下载失败时保留原件，不触及章节文件。"""
    if raw is None:
        return
    if path.read_bytes() != raw:
        raise ValueError(f"{path.name} 已被其他操作更新，请重试")
    backup = path.with_name(f"{path.name}.{time.time_ns()}.bak")
    with backup.open("xb") as fp:
        fp.write(raw)
    print(f"[repair] {path.name} 格式异常，已备份为 {backup.name}", flush=True)


def publish_bulk_media(root: Path) -> None:
    """下载管理完成整批演出资源后，才放行本批新增、已验证的媒体。"""
    records = library.chapter_files(root)
    ready = {sid for sid, row in records.items() if row.get("pending") and row.get("mediaSize")}
    if ready:
        result = dict(records)
        for sid in ready:
            result[sid] = dict(records[sid])
            result[sid].pop("pending")
        write(root / "_chapter_files.json", dump(result))


def _phase(text):
    print(f"[phase] {text}", flush=True)


def _why(exc):
    if isinstance(exc, requests.exceptions.SSLError):
        return "证书校验未通过"
    if isinstance(exc, requests.Timeout) or "timed out" in str(exc).lower():
        return "连接超时"
    if isinstance(exc, requests.HTTPError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, requests.RequestException):
        return "连接失败"
    return "返回内容不完整或格式已变化"


def _backup_only():
    return os.getenv("TERRASTORY_STORY_SOURCE", "").lower() == "gamedata"


class _Regression(ValueError):
    pass


def _remote(old, *, probe=False):
    """Read directory tables without writing; the caller decides whether to publish."""
    if not _backup_only():
        try:
            _phase("正在连接多语剧情源")
            idx = parse_bundle_index(need_media=False)
            if probe:
                try:
                    meta = json.loads((config.LIBRARY / "_meta.json").read_bytes())
                    if (isinstance(meta, dict) and meta.get("bundle") == idx["bundle"]
                            and meta.get("catalog_entries") == len(old)):
                        return old, {}, {}, idx["bundle"], "terra"
                except (OSError, ValueError):
                    pass
            _phase("正在读取剧情、档案、模组和集成战略目录")
            rows, files, scenes = read_catalog(idx["groups"])
            known = {r["id"] for r in rows}
            missing = [r for r in old if r["id"] not in known]
            # 备用源可能先收录新活动。多语目录追上之前仍保留它们。
            if any(row.get("sourceProvider") != "gamedata" for row in missing):
                raise _Regression("多语源缺少已有章节，保留现有目录")
            rows.extend(missing)
            return rows, files, scenes, idx["bundle"], "terra"
        except _Regression:
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError, RecursionError) as exc:
            _phase(f"多语源{_why(exc)}，正在切换至中文备用目录")
    else:
        _phase("正在获取中文备用目录")
    from pipeline import catalog_fallback
    rows, domain = catalog_fallback.merged_catalog(old)
    return rows, {}, {}, domain, "gamedata"


def check_updates(old):
    rows, _, scenes, _, provider = _remote(old, probe=True)
    known = {r["id"] for r in old}
    added = sum(row["id"] not in known for row in rows)
    changed = False
    if scenes:
        cached = cached_paths(config.LIBRARY, known)
        changed = bool(cached and set(cached) != set(scenes)) or any(
            row.get("sourceProvider") == "gamedata" and not any(
                new["id"] == row["id"] and new.get("sourceProvider") == "gamedata" for new in rows)
            for row in old)
    return dict(available=bool(added or changed), added=added, provider=provider,
                hint="仅核对了中文剧情目录，其他分类待多语源恢复后再检查。" if provider == "gamedata" else "")


def _catalog_only(root):
    current = root / "catalog.json"
    damaged = None
    old = []
    if current.is_file():
        raw = current.read_bytes()
        try:
            old = library.parse_catalog(raw)
        except (ValueError, RecursionError):
            damaged = raw
    # 新装时若主源中断，备用源在内置全分类目录的基础上增补，不能删掉非剧情分类。
    baseline = old
    if not baseline and damaged is None:
        seed = catalog_updates.snapshot()
        if seed:
            baseline = seed["rows"]
    try:
        rows, files, scenes, bundle, provider = _remote(baseline)
    except _Regression:
        raise
    except ValueError as exc:
        print(f"[error] {exc}", flush=True)
        timed_out = re.search(r"timeout|超时", str(exc), re.I)
        reason = "中文备用目录超时" if timed_out else "中文备用目录下载或校验失败"
        print(f"[user-error] {reason}。已有目录和正文会保留，请稍后重试。", flush=True)
        return 1
    catalog_updates.carry_dates(rows, baseline)
    raw = dump(rows)
    if not library.parse_catalog(raw):
        raise ValueError("空目录")
    _phase("正在校验并保存目录")
    if provider == "terra":
        mapping = {sid: (group, path) for (group, path), ids in scenes.items() for sid in ids}
        write(root / "_reading_paths.json", dump(mapping))
    elif not old and baseline:
        write(root / "_reading_paths.json", dump(seed["paths"]))
    for name, data in files.items():
        write(root / name, data)
    _backup_damaged(current, damaged)
    write(current, raw)
    write(root / "_meta.json", dump({"source": provider, "bundle": bundle,
          "catalog_entries": len(rows), "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}))
    extra = len({r["id"] for r in rows} - {r["id"] for r in baseline})
    title = "多语目录" if provider == "terra" else "中文备用目录（保留已有其他分类）"
    message = f"{title}已更新，共 {len(rows)} 条" + (f"，新增 {extra} 条。" if old else "。")
    print(f"[result] {message}", flush=True)
    return 0


class _Unavailable(Exception):
    """The primary record was not usable; try a validated local or secondary record."""


def _alternate_chapter(args, selected):
    import hashlib
    from pipeline import story_fallback as fallback
    root = args.library_dir
    catalog = library.parse_catalog((root / "catalog.json").read_bytes())
    rows = {r["id"]: r for r in catalog}
    if not selected <= rows.keys():
        raise ValueError("章节目录已变化，请先更新目录")
    records = dict(library.chapter_files(root))
    # 备用版的正文不能占用多语分片的修订标识，否则恢复联网后会误判已是最新版。
    sources = root / "_sources.json"
    try:
        known = json.loads(sources.read_bytes())
        if not isinstance(known, dict):
            known = {}
    except (ValueError, OSError, RecursionError):
        known = {}
    bad, unsupported = [], 0
    for i, sid in enumerate(sorted(selected), 1):
        row = rows[sid]
        dst = root / "scene" / (sid + ".json")
        asset = fallback.asset_for(row)
        info = local_record(dst, sid)
        if info and args.what == "reading":
            # 已有多语正文不降级；旧版配音、搜索、阅读进度继续使用原行号。
            records[sid] = {**records.get(sid, {}), **info}
            continue
        if not asset:
            unsupported += 1
            continue
        if not re.fullmatch(r"(?:activities|obt)/[\w-]+(?:/[\w-]+)*", asset):
            raise ValueError("剧本路径无效")
        try:
            story = root.parent / "story"
            src = story / (asset + ".txt")
            if not src.resolve().is_relative_to(root.parent.resolve()) or src.is_symlink():
                raise ValueError("剧本路径超出剧情库")
            script = src.read_text("utf-8-sig") if src.is_file() and src.stat().st_size else fallback.load_script(row)
            if args.what == "media":
                if not info or not src.is_file():
                    raise ValueError("缺少已验证的本章正文或剧本")
                scene = json.loads(dst.read_bytes())
                old_media = next((p for p in (root / "media").glob(f"{sid}.*.json")
                                  if local_record(p, sid, media=True)), None)
                if old_media and scene.get("sourceProvider") != "gamedata":
                    rec = local_record(old_media, sid, media=True)
                else:
                    raw = dump(fallback.build_media(row, script, scene))
                    name = f"{sid}.{hashlib.sha256(raw).hexdigest()[:8]}.json"
                    rec = _record(sid, json.loads(raw), len(raw), name)
                    write(root / "media" / name, raw)
                records[sid] = {**records.get(sid, {}), **info, **rec}
                records[sid].pop("pending", None)
                finish_media(root, {sid: rec["media"]})
            else:
                scene = fallback.fetch_record(row, script)
                raw = dump(scene)
                rec = _record(sid, scene, len(raw))
                if not src.is_file() or not src.stat().st_size:
                    write(src, script.encode("utf-8"))
                if sid in known:
                    known.pop(sid)
                    write(sources, dump(known))
                write(dst, raw)
                records[sid] = {**records.get(sid, {}), **rec}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"[error] {sid} {exc}", flush=True)
            bad.append(sid)
            if len(bad) >= 3 and len(bad) == i:
                break
        print(f"  {i}/{len(selected)} errors={len(bad)}", flush=True)
        if i % 10 == 0:
            write(root / "_chapter_files.json", dump(records))
    write(root / "_chapter_files.json", dump(records))
    if bad or unsupported:
        if bad:
            print("[user-error] 备用剧本下载或校验失败。已完成的章节会保留，可稍后重试。", flush=True)
        else:
            print("[user-error] 本章需要多语源。中文备用源支持主线、活动、故事集和干员密录，请稍后重试。", flush=True)
        return 1
    print("[result] 已使用中文备用源。已有多语正文已保留。", flush=True)
    return 0


def sync(args, *, use_cache: bool = True) -> int:
    selected = set(getattr(args, "scene", ()))
    if args.what == "catalog" and not selected and not args.limit:
        return _catalog_only(args.library_dir)
    if selected and args.what in ("reading", "media"):
        if any(not re.fullmatch(r"[A-Za-z0-9_-]+", sid) for sid in selected):
            raise ValueError("章节编号无效")
        try:
            if _backup_only():
                raise _Unavailable("已指定备用线路")
            if args.what == "reading" and len(selected) == 1 and use_cache:
                sid = next(iter(selected))
                existing = args.library_dir / "scene" / (sid + ".json")
                if (not args.force and local_record(existing, sid)
                        and json.loads(existing.read_bytes()).get("sourceProvider") == "gamedata"
                        and getattr(args, "reuse_story", False)):
                    _phase("正在复用已下载的中文正文")
                    return 0
            if args.what == "media" and len(selected) == 1:
                sid = next(iter(selected))
                if re.fullmatch(r"ak_[A-Za-z0-9_-]+", sid):
                    scene = args.library_dir / "scene" / (sid + ".json")
                    if (scene.is_file() and local_record(scene, sid)
                            and json.loads(scene.read_bytes()).get("sourceProvider") == "gamedata"):
                        raise _Unavailable("正在匹配已下载的中文剧本")
            return _sync(args, use_cache=use_cache)
        except (requests.RequestException, _Unavailable) as exc:
            reason = str(exc) if isinstance(exc, _Unavailable) else "多语源" + _why(exc)
            _phase(reason + "，使用中文备用源")
            return _alternate_chapter(args, selected)
    return _sync(args, use_cache=use_cache)




def _sync(args, *, use_cache: bool = True) -> int:
    root = args.library_dir
    scene_dir, media_dir = root / "scene", root / "media"
    selected = set(getattr(args, "scene", ()))
    bulk = args.what == "all" and os.environ.get("TS_SETUP_BULK") == "1"
    catalog_path = root / "catalog.json"
    old = {}
    damaged_catalog = None
    if catalog_path.is_file():
        raw = catalog_path.read_bytes()
        try:
            old = {e["id"]: e for e in library.parse_catalog(raw)}
        except (ValueError, RecursionError):
            if selected or args.limit or args.what not in ("catalog", "reading", "all"):
                raise ValueError("本地剧情目录已损坏，请先重新下载目录") from None
            damaged_catalog = raw
    cached = cached_paths(root, selected) if selected and args.what == "reading" and use_cache else {}
    if cached:
        catalog, files, scenes = list(old.values()), {}, cached
    else:
        idx = parse_bundle_index(need_media=False) if args.what in ("reading", "catalog") else parse_bundle_index()
        print(f"[bundle] {idx['bundle']} -> {root}", flush=True)
        if selected and args.what == "media":
            catalog, files, scenes = list(old.values()), {}, {}
        else:
            catalog, files, scenes = read_catalog(idx["groups"])
    current = {e["id"]: e for e in catalog}
    if selected and selected <= old.keys() and any(
            old[sid].get("sourceProvider") == "gamedata" for sid in selected - current.keys()):
        raise _Unavailable("多语源尚未收录此章")
    if selected and (not selected <= old.keys() or not selected <= current.keys()):
        raise ValueError("章节目录已变化，请先更新目录")
    if not selected and old.keys() - current.keys():
        raise ValueError(f"上游缺少 {len(old.keys()-current.keys())} 个已有条目，保留现有目录")
    revisions = root / "_sources.json"
    saved = {}
    damaged_revisions = None
    # 目录和单独的演出更新都不依赖正文分片版本。版本记录损坏时重新核对正文。
    if args.what not in ("catalog", "media") and revisions.is_file():
        raw = revisions.read_bytes()
        try:
            saved = json.loads(raw)
            if not isinstance(saved, dict) or any(not isinstance(v, str) for v in saved.values()):
                raise ValueError
        except (ValueError, RecursionError):
            damaged_revisions, saved = raw, {}
    # 只携带这一批的增量；正文和演出由不同进程下载，写回时保留另一批的记录。
    updates = {}

    def save_updates():
        if not updates:
            return
        before = library.chapter_files(root)
        records = dict(before)
        for sid, info in updates.items():
            records[sid] = {**records.get(sid, {}), **info}
            if sid in selected and args.what == "media" and info.get("mediaSize"):
                records[sid].pop("pending", None)
        if records != before:
            write(root / "_chapter_files.json", dump(records))
        updates.clear()

    changed = {sid for sid in current if current[sid] != old.get(sid)}
    jobs = []
    active = {}
    for (group, path), ids in scenes.items():
        if args.what not in ("all", "reading") and GROUPS.get(args.what) != group:
            continue
        todo = []
        for sid in ids:
            if selected and sid not in selected:
                continue
            dst = scene_dir / (sid + ".json")
            same = saved.get(sid) == path or (args.additions_only and sid not in saved and sid not in changed)
            if not args.force and same:
                info = local_record(dst, sid)
                if info:
                    updates[sid] = info
                    continue
                if dst.is_file():
                    updates[sid] = {"size": 0}
            todo.append(sid)
        if todo:
            jobs.append((path, todo, fetch_scenes, (path, group, todo, scene_dir)))
    if args.what in ("all", "media", "roguelike"):
        for kind, index in idx["media"].items():
            if args.what == "roguelike" and kind != "integrated-strategy-media":
                continue
            table = media_index(http_get(SITE + index).decode("utf-8"))
            print(f"[{kind}] {len(table)} 份", flush=True)
            existing = {p.stem.rsplit(".", 1)[0]: p for p in media_dir.glob("*.json")}
            for sid, sha in table.items():
                if sid not in current or (selected and sid not in selected):
                    continue
                dst = media_dir / f"{sid}.{sha[:8]}.json"
                active[sid] = dst.name
                candidate = existing.get(sid, dst) if args.additions_only and sid not in changed else dst
                if not args.force and candidate.is_file() and (info := local_record(candidate, sid, media=True)):
                    active[sid] = candidate.name
                    updates.setdefault(sid, {}).update(info)
                    continue
                if not dst.is_file() or (not args.force and candidate == dst):
                    # 若进程在写文件后、汇总结果前被取消，不能把新分片当作旧版可播内容。
                    updates.setdefault(sid, {}).update(media=dst.name, mediaSize=0)
                    if bulk and sid.startswith("ak_") and sid not in existing:
                        updates[sid]["pending"] = True
                path = f"/assets/{kind}/{sid}.{sha}.json"
                jobs.append((path, [], fetch_media, (path, sid, dst)))
    if selected and args.what == "media" and selected - active.keys():
        raise _Unavailable("多语源没有这章的演出数据")
    if active:
        save_updates()
    jobs.sort(key=lambda j: (not any(k not in old for k in j[1]), not j[1]))
    if args.limit:
        jobs = jobs[:args.limit]
    print(f"[plan] {len(catalog)} 条，新增 {len(current.keys()-old.keys())}，下载 {len(jobs)} 个分片", flush=True)
    errors = 0
    network_error = None
    revisions_changed = False
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(fn, *a): (path, ids) for path, ids, fn, a in jobs}
        for i, fut in enumerate(as_completed(pending), 1):
            path, ids = pending[fut]
            try:
                for sid, info in fut.result().items():
                    updates.setdefault(sid, {}).update(info)
                if ids:
                    saved.update(dict.fromkeys(ids, path))
                    revisions_changed = True
            except Exception as exc:
                if isinstance(exc, requests.RequestException):
                    network_error = exc
                errors += 1
                print(f"[error] {path} {exc}", flush=True)
            if i % 20 == 0 or i == len(jobs):
                print(f"  {i}/{len(jobs)} errors={errors} {time.monotonic()-t0:.1f}s", flush=True)
                if revisions_changed:
                    _backup_damaged(revisions, damaged_revisions)
                    write(revisions, dump(saved))
                    damaged_revisions, revisions_changed = None, False
    save_updates()
    if selected and network_error and (not cached or not isinstance(network_error, requests.HTTPError)):
        raise network_error
    if errors and cached:
        print("[retry] 已保存的分片地址可能过期，重新获取目录后重试一次", flush=True)
        return _sync(args, use_cache=False)
    if errors:
        print(f"有 {errors} 个分片失败，保留原目录，重试同一命令即可续传")
        return 1
    if not args.limit:
        if active:
            finish_media(root, {k: v for k, v in active.items() if (media_dir / v).is_file()})
        if selected and args.what == "media":
            return 0
        if args.what in ("all", "media", "roguelike", "scenes"):
            add_illustrations(root, catalog, updates)
            save_updates()
    if args.what == "roguelike" and not args.limit:
        # 单独补集成战略时，保留其他来源已发布的目录版本。
        rogue_ids = {s for (group, _), ids in scenes.items() if group == "roguelike" for s in ids}
        merged = [row for sid, row in old.items() if sid not in rogue_ids]
        merged.extend(row for row in catalog if row["id"] in rogue_ids)
        write(catalog_path, dump(merged))
    if args.what in ("all", "reading", "catalog") and not args.limit:
        if not cached:
            mapping = {sid: (group, path) for (group, path), ids in scenes.items() for sid in ids}
            write(root / "_reading_paths.json", dump(mapping))
        if selected:
            return 0
        for name, raw in files.items():
            write(root / name, raw)
        _backup_damaged(catalog_path, damaged_catalog)
        catalog_updates.carry_dates(catalog, old.values())
        write(catalog_path, dump(catalog))
        write(root / "_meta.json", dump({"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                         "bundle": idx["bundle"], "catalog_entries": len(catalog)}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--what", default="all", choices=["all", "reading", "catalog", *GROUPS, "media"])
    ap.add_argument("--scene", action="append", default=[], help="已发布目录内的章节，可重复指定")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--reuse-story", action="store_true", help="下载演出时复用已有备用正文")
    ap.add_argument("--additions-only", action="store_true", help="首次接管无版本记录的镜像时只补新章节与目录变动的章节")
    ap.add_argument("--library-dir", type=Path, default=config.LIBRARY)
    args = ap.parse_args()
    if args.scene and (args.what not in ("reading", "media") or args.limit):
        ap.error("--scene 只用于 reading 或 media，不与 --limit 合用")
    try:
        return sync(args)
    except _Regression as exc:
        print(f"[user-error] {exc}。可稍后再试。", flush=True)
        return 1
    except requests.RequestException as exc:
        print(f"[user-error] 多语剧情源{_why(exc)}。可先更新目录并按章下载中文剧情。", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
