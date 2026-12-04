"""从公开源镜像剧情库：目录 / 章节正文 / 演出数据。

数据源是 terra-library.pages.dev 的静态分片（Cloudflare Pages），
结构：目录 JSON + 每章一个 <id>-<hash>.json + 图文演出 <id>.<shahash>.json。
文件名带内容哈希，所以必须先从站点 bundle 里解析出 id -> 文件名 的映射。

用法:
    python pipeline/fetch_library.py --what all --workers 24
    python pipeline/fetch_library.py --what catalog      # 只拉三本目录
    python pipeline/fetch_library.py --what scenes --limit 20
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terrastory import config  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory/0.1"}
SITE = config.SITE


def http_get(url: str, retries: int = 4, timeout: int = 40) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"GET 失败 {url}: {last}")


def parse_bundle_index() -> dict:
    """从首页 HTML + 主 bundle 解析出文件名映射。"""
    html = http_get(SITE + "/").decode("utf-8", "replace")
    m = re.search(r'src="(/assets/index-[^"]+\.js)"', html)
    if not m:
        raise RuntimeError("找不到主 bundle")
    bundle = http_get(SITE + m.group(1)).decode("utf-8", "replace")

    # ./reader-assets/<id>.json -> ./<id>-<hash>.js
    scenes = dict(
        re.findall(
            r'\./reader-assets/([A-Za-z0-9_\-\.]+)\.json":\(\)=>A\(\(\)=>import\(`\./([A-Za-z0-9_\-]+-[A-Za-z0-9_\-]+)\.js`',
            bundle,
        )
    )
    # 各类资源分组：reader / profile / module / people / combat / dictionary
    groups: dict[str, dict[str, str]] = {}
    for g, sid, wrapper in re.findall(
        r'\./([a-z\-]+-assets)/([A-Za-z0-9_\-\.]+)\.json":\(\)=>A\(\(\)=>import\(`\./([A-Za-z0-9_\-]+-[A-Za-z0-9_\-]+)\.js`',
        bundle,
    ):
        groups.setdefault(g, {})[sid] = wrapper

    # 三本目录在 bundle 里都叫 ./reader-assets/directory.json，只是指向不同 wrapper，
    # 所以 dict 会被覆盖 —— 单独按 wrapper 名抓全部。
    dirs = sorted(set(re.findall(r"`\./(directory-[A-Za-z0-9_\-]+)\.js`", bundle)))
    mm = re.search(r'media-assets-([A-Za-z0-9_\-]+)\.js', bundle)
    return {
        "bundle": m.group(1),
        "scenes": groups.get("reader-assets", {}),
        "groups": {k: len(v) for k, v in groups.items()},
        "group_map": groups,
        "directory_wrappers": dirs,
        "media_js": f"media-assets-{mm.group(1)}.js" if mm else None,
    }


def resolve_json(wrapper_js: str) -> str:
    """一层 wrapper js 只是把 /assets/xxx.json 导出，取出真实 json 路径。"""
    txt = http_get(f"{SITE}/assets/{wrapper_js}").decode("utf-8", "replace")
    m = re.search(r"/assets/([^`\"]+\.json)", txt)
    if not m:
        raise RuntimeError(f"wrapper 解析失败: {wrapper_js}")
    return m.group(1)


def fetch_one_scene(sid: str, wrapper: str, out_dir: Path) -> tuple[str, str, int]:
    dst = out_dir / f"{sid}.json"
    if dst.is_file() and dst.stat().st_size > 0:
        return sid, "skip", dst.stat().st_size
    jname = resolve_json(wrapper if wrapper.endswith(".js") else wrapper + ".js")
    raw = http_get(f"{SITE}/assets/{jname}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    tmp.replace(dst)
    return sid, "ok", len(raw)


def fetch_media(pid: str, h: str, out_dir: Path) -> tuple[str, str, int]:
    dst = out_dir / f"{pid}.{h[:8]}.json"
    if dst.is_file() and dst.stat().st_size > 0:
        return pid, "skip", dst.stat().st_size
    raw = http_get(f"{SITE}/assets/story-media/{pid}.{h}.json")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    tmp.replace(dst)
    return pid, "ok", len(raw)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--what", default="all", choices=["all", "catalog", "scenes", "profile", "module", "media"])
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    config.SCENE.mkdir(parents=True, exist_ok=True)
    config.MEDIA.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    idx = parse_bundle_index()
    print(f"[bundle] {idx['bundle']}  scenes={len(idx['scenes'])}  dirs={idx['directory_wrappers']}", flush=True)

    meta = {"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "bundle": idx["bundle"]}

    # ---- 目录 ----
    if args.what in ("all", "catalog"):
        merged = []
        for dwrap in idx["directory_wrappers"]:
            if dwrap.endswith("diUAB3vG"):
                continue  # 人物资料目录（people-assets），不是剧情三类
            jname = resolve_json(dwrap + ".js")
            raw = http_get(f"{SITE}/assets/{jname}")
            entries = json.loads(raw)
            (config.LIBRARY / jname).write_bytes(raw)
            merged.extend(entries)
            print(f"[catalog] {jname}: {len(entries)} 条", flush=True)
        (config.LIBRARY / "catalog.json").write_text(
            json.dumps(merged, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        meta["catalog_entries"] = len(merged)
        print(f"[catalog] 合计 {len(merged)} 条", flush=True)

    # ---- 章节正文 ----
    if args.what in ("all", "scenes", "profile", "module"):
        src = {
            "scenes": ("reader-assets", config.SCENE),
            "profile": ("profile-assets", config.SCENE),
            "module": ("module-assets", config.SCENE),
        }[args.what if args.what != "all" else "scenes"]
        gname, godir = src
        items = sorted(idx["group_map"].get(gname, {}).items())
        if args.what in ("all", "scenes"):
            items = [(k, v) for k, v in items if not k.startswith(("search", "directory", "unavailable"))]
        if args.limit:
            items = items[: args.limit]
        godir.mkdir(parents=True, exist_ok=True)
        print(f"[{gname}] 待处理 {len(items)}", flush=True)
        done = ok = skip = fail = 0
        errs = []
        with ThreadPoolExecutor(args.workers) as ex:
            futs = [ex.submit(fetch_one_scene, k, v, godir) for k, v in items]
            for f in as_completed(futs):
                done += 1
                try:
                    _, st, _ = f.result()
                    ok += st == "ok"
                    skip += st == "skip"
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    if len(errs) < 10:
                        errs.append(str(e))
                if done % 200 == 0:
                    print(f"  {done}/{len(items)} ok={ok} skip={skip} fail={fail} "
                          f"{time.time()-t0:.0f}s", flush=True)
        print(f"[{gname}] ok={ok} skip={skip} fail={fail}", flush=True)
        if errs:
            print("  错误样例:", *errs[:5], sep="\n    ")
        meta[gname] = {"ok": ok, "skip": skip, "fail": fail}

    # ---- 演出/图文数据 ----
    if args.what in ("all", "media"):
        if not idx["media_js"]:
            print("[media] 未找到 media-assets，跳过")
        else:
            js = http_get(f"{SITE}/assets/{idx['media_js']}").decode("utf-8", "replace")
            # 上游清单里键的写法不统一：活动是裸键 "..._beg:`hash`"，
            # 主线是带引号 "\"ak_obt_main_..._beg\":`hash`"。正则必须容忍可选引号，
            # 否则主线那 426 条会被静默漏掉（表现为"演出数据未镜像"）。
            pairs = re.findall(r'"?(?<![A-Za-z0-9_\-])([A-Za-z0-9_\-]+)"?\s*:\s*`([a-f0-9]{64})`', js)
            if args.limit:
                pairs = pairs[: args.limit]
            print(f"[media] 待处理 {len(pairs)}", flush=True)
            ok = skip = fail = 0
            with ThreadPoolExecutor(args.workers) as ex:
                futs = [ex.submit(fetch_media, p, h, config.MEDIA) for p, h in pairs]
                for i, f in enumerate(as_completed(futs), 1):
                    try:
                        _, st, _ = f.result()
                        ok += st == "ok"
                        skip += st == "skip"
                    except Exception:  # noqa: BLE001
                        fail += 1
                    if i % 200 == 0:
                        print(f"  {i}/{len(pairs)} ok={ok} skip={skip} fail={fail} "
                              f"{time.time()-t0:.0f}s", flush=True)
            print(f"[media] ok={ok} skip={skip} fail={fail}", flush=True)
            meta["media"] = {"ok": ok, "skip": skip, "fail": fail}

    (config.LIBRARY / "_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"[done] {time.time()-t0:.0f}s -> {config.LIBRARY}", flush=True)


if __name__ == "__main__":
    main()
