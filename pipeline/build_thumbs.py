"""立绘缩略图：data/assets/characters/<dir>/ → data/thumbs/<dir>.webp

原图整张 1–2 MB、1024² 起步，直接当 hover 预览会把显卡和带宽都点着。
这里一次性把每个角色目录压缩成「高 220px、webp q82」的小图（几十 KB），
生成页浮层只加载它。

跑法（GLM 环境，Pillow 12 + libwebp）:
    F:\\commuting\\envs\\glm\\Scripts\\python.exe pipeline/build_thumbs.py
    F:\\commuting\\envs\\glm\\Scripts\\python.exe pipeline/build_thumbs.py --force
    ... --limit 50        # 只做前 50 个（冒烟测试）
    ... --jobs 8          # 并行进程数（默认 min(8, cpu)）

产物：
    data/thumbs/<dir>.webp                 高 220（宽按比例），RGBA 保透明
    data/thumbs/index.json                 {"<dir>": {"w":…, "h":…, "src":"…"}, …}

选择变体的规则（一个目录里有 1–8 个表情/姿势变体）：
    1. `<dir>$1.png`      游戏里最常用的正面立绘
    2. `<dir>.png`        没有 $1 的目录基本都是这个（和 sim 的 char-local 一致）
    3. 文件名自然序第一张  兜底（注意 avg_226_weed_1 里有张叫 5.png，必须排在上面两条后面）

幂等：缩略图存在且 mtime 不早于源图就跳过；源图删掉的目录会从 index 里清掉
（webp 本身不删，留着不占多少空间，也免得误删别人的手工产物）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
CHARACTERS = ROOT / "data" / "assets" / "characters"
THUMBS = ROOT / "data" / "thumbs"
INDEX = THUMBS / "index.json"

HEIGHT = 220          # 浮层预览高度（pages.css 里 .pt-img 同尺寸）
QUALITY = 82
EXT = ".png"
_NAT = re.compile(r"(\d+)")


def pick_source(d: Path, overlays=()) -> Path | None:
    """一个角色目录里挑代表变体：$1 → 同名 → 自然序第一张。"""
    files = [p for p in d.iterdir() if p.is_file() and f"{d.name}/{p.stem}".lower() not in overlays]
    imgs = [p for p in files if p.suffix.lower() == EXT]
    if not imgs:
        imgs = [p for p in files if p.suffix.lower() in (".jpg", ".jpeg", ".webp")]
    if not imgs:
        return None
    base = d.name
    by_stem = {p.stem.lower(): p for p in imgs}
    hit = by_stem.get(f"{base}$1".lower()) or by_stem.get(base.lower())
    if hit:
        return hit
    return sorted(imgs, key=lambda p: [int(t) if t.isdigit() else t.lower() for t in _NAT.split(p.name)])[0]


def _work(job: tuple[str, str, str, int, int, bool]) -> dict:
    """子进程：解码一张源图 → 写 webp。返回给主进程汇总的行。"""
    name, src_s, out_s, height, quality, force = job
    src, out = Path(src_s), Path(out_s)
    row = {"dir": name, "status": "ok"}
    try:
        if not force and out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            with Image.open(out) as im:
                row.update(w=im.width, h=im.height, size=out.stat().st_size, skipped=True)
            row["src"] = src_s
            return row
        with Image.open(src) as im:
            im.load()
            if im.height <= 0 or im.width <= 0:
                raise ValueError(f"空图 {im.size}")
            w = max(1, int(round(im.width * height / im.height)))
            # 大图先粗缩到 4 倍高度再 LANCZOS（一步缩到底对 4K 立绘偏慢）
            if im.height > height * 4:
                keep = height * 4
                nw = max(1, int(round(im.width * keep / im.height)))
                im = im.resize((nw, keep), Image.BILINEAR)
            thumb = im.convert("RGBA") if im.mode != "RGBA" else im
            thumb = thumb.resize((w, height), Image.LANCZOS)
            tmp = out.with_suffix(".webp.tmp")
            # method=5 而不是 6：本机实测 method=6 单张 1.3 s（libwebp 的暴力搜索在
            # 这个 CPU 上会掉进极慢分支），method=5 只要 18 ms 且体积一模一样（12.3 KB）。
            thumb.save(tmp, "WEBP", quality=quality, method=5)
            os.replace(tmp, out)
        row.update(w=w, h=height, size=out.stat().st_size, src=src_s)
    except Exception as e:  # noqa: BLE001 —— 坏图不能打断整批
        row.update(status="fail", error=f"{type(e).__name__}: {e}", src=src_s)
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="立绘 → webp 缩略图")
    ap.add_argument("--force", action="store_true", help="忽略 mtime，全部重做")
    ap.add_argument("--height", type=int, default=HEIGHT, help=f"缩略图高度（默认 {HEIGHT}）")
    ap.add_argument("--quality", type=int, default=QUALITY, help=f"webp 质量（默认 {QUALITY}）")
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 4), help="并行进程数")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个目录（冒烟测试用）")
    args = ap.parse_args(argv)

    if not CHARACTERS.is_dir():
        print(f"[thumbs] 缺少立绘目录：{CHARACTERS}", file=sys.stderr)
        return 2
    THUMBS.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    dirs = sorted(p for p in CHARACTERS.iterdir() if p.is_dir())
    if args.limit:
        dirs = dirs[: args.limit]

    jobs: list[tuple[str, str, str, int, int, bool]] = []
    no_src: list[str] = []
    # 单独的脸片和整身立绘位于同一目录，不能把缺底图的脸片做成角色缩略图。
    overlays = set()
    catalog = CHARACTERS.parent / "character.json"
    if catalog.is_file():
        try:
            groups = json.loads(catalog.read_bytes())
            overlays = {row["face"].lower() for group in groups.values() if isinstance(group, dict)
                        for row in group.get("array", []) if isinstance(row, dict) and isinstance(row.get("face"), str)}
        except (OSError, TypeError, ValueError, AttributeError):
            print("[thumbs] 角色表不可用，按文件名选择立绘", flush=True)
    for d in dirs:
        src = pick_source(d, overlays)
        if not src:
            no_src.append(d.name)
            continue
        jobs.append((d.name, str(src), str(THUMBS / f"{d.name}.webp"),
                     args.height, args.quality, args.force))

    print(f"[thumbs] {len(dirs)} 个角色目录 · {len(jobs)} 张待处理 · "
          f"目标 {args.height}px q{args.quality} · jobs={args.jobs}", flush=True)
    if no_src:
        print(f"[thumbs] 无可用源图 {len(no_src)} 个：{no_src[:5]}", flush=True)

    rows: list[dict] = []
    done = 0
    with ProcessPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        for row in ex.map(_work, jobs, chunksize=16):
            rows.append(row)
            done += 1
            if done % 200 == 0:
                print(f"[thumbs]   {done}/{len(jobs)}", flush=True)

    ok = [r for r in rows if r["status"] == "ok"]
    bad = [r for r in rows if r["status"] != "ok"]
    fresh = [r for r in ok if not r.get("skipped")]
    skipped = len(ok) - len(fresh)
    total = sum(r["size"] for r in ok)
    elapsed = time.time() - t0

    # index.json：全量跑就从零重建（顺带清掉已删除目录），--limit 时保留其余旧条目
    old: dict = {}
    try:
        old = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.is_file() else {}
    except Exception:  # noqa: BLE001
        old = {}
    index: dict = dict(old) if args.limit else {}
    for r in ok:
        index[r["dir"]] = {
            "w": r["w"],
            "h": r["h"],
            "src": os.path.relpath(r["src"], ROOT).replace("\\", "/"),
        }
    for r in bad:                  # 重做失败的不该还留着旧尺寸
        index.pop(r["dir"], None)
    for name in no_src:
        index.pop(name, None)
    THUMBS.joinpath("index.json").write_text(
        json.dumps(dict(sorted(index.items())), ensure_ascii=False, indent=0) + "\n",
        encoding="utf-8",
    )

    avg = total / len(ok) if ok else 0
    print(
        f"[thumbs] 完成：成功 {len(ok)}（新生成 {len(fresh)} · 跳过 {skipped}）· "
        f"失败 {len(bad)} · 总 {total / 1024 / 1024:.1f} MB · 平均 {avg / 1024:.1f} KB · "
        f"耗时 {elapsed:.1f}s",
        flush=True,
    )
    if bad:
        for r in bad[:10]:
            print(f"[thumbs]   ✗ {r['dir']}: {r.get('error')}", flush=True)
        if len(bad) > 10:
            print(f"[thumbs]   …其余 {len(bad) - 10} 个失败同上", flush=True)
    print(f"[thumbs] index.json → {INDEX}（{len(index)} 条）", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
