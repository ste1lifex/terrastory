#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""补齐旁白 / NPC 池的固定参考音色（``_npc`` / ``end_admin_f`` / ``end_admin_m``）。

为什么单独一步
--------------
干员参考音色由 ``pipeline/fetch_voices.py`` 从 PRTS 的 ``voice_cn`` 下载；这三个
不是干员语音，而是终末地中文语音集的切片（来源见
``pipeline/seed/voice_refs/provenance.json``）：

* ``_npc``        旁白 / 无说话人台词（佩丽卡）
* ``end_admin_f`` 女性 / 无线索 NPC 池（女管理员）
* ``end_admin_m`` 男性 NPC 池（男管理员）

发布包不带 ``data/``、也不允许带音频，所以成品放在公共仓的固定路径
``pipeline/seed/voice_refs/``，首启下载到 ``data/voices/``——和角色表、演出剧本
一样走 GitHub raw + 两个镜像。缺了它们，配音会退到「随便一个干员音色」的兜底
（``library.npc_fallback_voice``），旁白/NPC 的听感就不对了。

用法：
    python pipeline/fetch_reserved_voices.py            # 补齐（已存在的跳过）
    python pipeline/fetch_reserved_voices.py --check    # 只检查，不下载
    python pipeline/fetch_reserved_voices.py --force    # 重下
    python pipeline/fetch_reserved_voices.py --out DIR  # 输出到别处（测试）
    python pipeline/fetch_reserved_voices.py --url-base URL  # 指定下载源（测试）
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config  # noqa: E402

VOICE_IDS = ("_npc", "end_admin_f", "end_admin_m")
SEED_DIR = ROOT / "pipeline" / "seed" / "voice_refs"

# 公共仓固定路径（和角色表 / 演出剧本同一套源，国内访问时走镜像兜底）
PUBLIC_BASE = ("https://raw.githubusercontent.com/ste1lifex/terrastory/"
               "main/pipeline/seed/voice_refs/")
MIRROR_BASES = (
    "https://ghfast.top/https://raw.githubusercontent.com/ste1lifex/"
    "terrastory/main/pipeline/seed/voice_refs/",
    "https://gh-proxy.com/https://raw.githubusercontent.com/ste1lifex/"
    "terrastory/main/pipeline/seed/voice_refs/",
)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory-voice-refs/1.0"
TIMEOUT = 60.0
MIN_WAV_BYTES = 10_000


def log(msg: str) -> None:
    print(msg, flush=True)


def target_dir(out: str | None) -> Path:
    return Path(out).expanduser().resolve() if out else config.VOICES


def valid_pair(d: Path, vid: str) -> bool:
    wav = d / f"{vid}.wav"
    txt = d / f"{vid}.txt"
    try:
        if not wav.is_file() or wav.stat().st_size < MIN_WAV_BYTES:
            return False
        with wav.open("rb") as fh:
            if fh.read(4) != b"RIFF":
                return False
        return txt.is_file() and bool(txt.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _http_get(url: str, retries: int = 3) -> bytes:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read()
            if not body:
                raise RuntimeError("empty body")
            return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise
            last = exc
        except Exception as exc:  # noqa: BLE001 - 网络错误是常态
            last = exc
        if attempt + 1 < retries:
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(str(last))


def _write_atomic(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dst)


def from_seed(d: Path, vid: str) -> bool:
    """源码树里直接复制（开发机 / 从源码跑），不联网。"""
    src_wav = SEED_DIR / f"{vid}.wav"
    src_txt = SEED_DIR / f"{vid}.txt"
    if not (src_wav.is_file() and src_txt.is_file()):
        return False
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_wav, d / f"{vid}.wav")
    shutil.copy2(src_txt, d / f"{vid}.txt")
    return True


def from_net(d: Path, vid: str, bases: tuple[str, ...], retries: int) -> tuple[bool, str]:
    last = ""
    for base in bases:
        try:
            wav = _http_get(base + f"{vid}.wav", retries=retries)
            if len(wav) < MIN_WAV_BYTES or wav[:4] != b"RIFF":
                last = f"not a wav ({len(wav)} B)"
                continue
            txt = _http_get(base + f"{vid}.txt", retries=retries)
            text = txt.decode("utf-8", "replace").strip()
            if not text:
                last = "empty txt"
                continue
            _write_atomic(d / f"{vid}.wav", wav)
            _write_atomic(d / f"{vid}.txt", text.encode("utf-8"))
            return True, ""
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code} {base.split('/')[2]}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
    return False, last


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="补齐旁白 / NPC 池参考音色（_npc + 两个管理员）")
    ap.add_argument("--check", action="store_true", help="只检查，不下载")
    ap.add_argument("--force", action="store_true", help="已存在的也重下")
    ap.add_argument("--out", default="", help="输出目录（默认 data/voices）")
    ap.add_argument("--url-base", default="", help="覆盖下载源（测试用）")
    ap.add_argument("--retries", type=int, default=3, help="单文件重试次数")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    d = target_dir(args.out or None)
    bases = ((args.url_base,) if args.url_base else (PUBLIC_BASE,) + MIRROR_BASES)
    todo = [vid for vid in VOICE_IDS
            if args.force or not valid_pair(d, vid)]
    have = [vid for vid in VOICE_IDS if vid not in todo]

    log(f"[voice-refs] 目标 {d}")
    log(f"[voice-refs] 已有 {len(have)}/{len(VOICE_IDS)}；待补 {len(todo)}")
    if args.check:
        for vid in VOICE_IDS:
            log(f"  {'✅' if vid in have else '❌'} {vid}")
        return 0 if not todo else 2
    if not todo:
        log("[voice-refs] 齐全 ✓")
        return 0

    d.mkdir(parents=True, exist_ok=True)
    failed: list[tuple[str, str]] = []
    for vid in todo:
        # --url-base 是「明确指定源」，不再走本地 seed（测试镜像 / 排障用）
        if not args.force and not args.url_base and from_seed(d, vid):
            log(f"  · {vid}: 从仓库 seed 复制")
            continue
        ok, why = from_net(d, vid, bases, args.retries)
        if ok:
            log(f"  · {vid}: 下载完成")
        else:
            failed.append((vid, why))
            log(f"  ! {vid}: 失败（{why[:120]}）")

    if failed:
        log("")
        log("[voice-refs] 有音色没补齐（检查网络 / GitHub 镜像后重跑）：")
        for vid, why in failed:
            log(f"  - {vid}: {why[:120]}")
        return 1
    log("[voice-refs] 完成 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
