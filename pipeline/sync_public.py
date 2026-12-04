# -*- coding: utf-8 -*-
"""把主仓 HEAD 同步到 GitHub 公共仓工作副本（`_github/`）。

为什么需要它：公共仓是「单次提交、无历史」的干净快照，不能直接从主仓推
（主仓 .git 里有 100+ MB 旧字体/截图）。所以每次发版 / 改文档后要重新导出。

为什么不用 `git archive`：主仓没有 `.gitattributes`，导出时二进制文件会被
行尾转换破坏（`Widget_ScenarioSimulator.raw`、图标 svg 都踩过）。这里改成
逐文件 `git show HEAD:<path>` 取原始字节，写完再回读校验哈希。

用法：
    python pipeline/sync_public.py                    # 同步 + 提交（不推送）
    python pipeline/sync_public.py --push             # 同步 + 提交 + 推 GitHub
    python pipeline/sync_public.py --message "..."    # 自定义提交信息
    python pipeline/sync_public.py --dry-run          # 只看会改什么
    python pipeline/sync_public.py --dest D:/x        # 指定公共仓目录
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEST = ROOT / "_github"
# 公共仓里独有、不能被同步覆盖掉的文件
PROTECTED = {".gitattributes", ".git", ".gitignore"}


def git(*args: str, cwd: Path | None = None, binary: bool = False) -> bytes:
    p = subprocess.run(["git", *args], cwd=str(cwd or ROOT),
                       capture_output=True, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{p.stderr.decode('utf-8', 'replace')[:400]}")
    return p.stdout if binary else p.stdout.decode("utf-8", "replace")


def head_files() -> list[str]:
    """主仓 HEAD 里的全部文件（不是工作区，避免把未提交的改动带出去）。"""
    out = git("ls-tree", "-r", "--name-only", "-z", "HEAD")
    return [x for x in out.split("\x00") if x]


def is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def same_content(a: bytes, b: bytes) -> bool:
    """文本按行尾归一后比较（Windows 工作区是 CRLF，git 里是 LF）；
    二进制必须逐字节一致。"""
    if is_binary_bytes(a) or is_binary_bytes(b):
        return a == b
    return a.replace(b"\r\n", b"\n") == b.replace(b"\r\n", b"\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="同步主仓 HEAD 到公共仓工作副本")
    ap.add_argument("--dest", default=str(DEFAULT_DEST))
    ap.add_argument("--message", default="")
    ap.add_argument("--push", action="store_true", help="提交后推 origin")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dest = Path(args.dest).resolve()
    if not (dest / ".git").is_dir():
        print(f"× {dest} 不是 git 仓库（需要先用 git init 建公共仓）", file=sys.stderr)
        return 2

    files = head_files()
    print(f"[sync] 主仓 HEAD {len(files)} 个文件 → {dest}")

    written = removed = same = 0
    for rel in files:
        if rel in PROTECTED:
            continue
        data = git("show", f"HEAD:{rel}", binary=True)
        target = dest / rel
        if target.is_file() and same_content(target.read_bytes(), data):
            same += 1
            continue
        if args.dry_run:
            print(f"  ~ {rel}")
            written += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        # 回读校验：二进制被破坏过一次，这次不信 write 的结果
        if not same_content(target.read_bytes(), data):
            print(f"× 写入校验失败：{rel}", file=sys.stderr)
            return 3
        written += 1

    # 删掉公共仓里已不存在的文件（保留 PROTECTED 与未跟踪的 .git）
    tracked = [x for x in git("ls-files", "-z", cwd=dest).split("\x00") if x]
    for rel in tracked:
        if rel in PROTECTED or rel in files:
            continue
        p = dest / rel
        if args.dry_run:
            print(f"  - {rel}")
            removed += 1
            continue
        if p.is_file():
            p.unlink()
        removed += 1

    print(f"[sync] 新增/更新 {written} · 删除 {removed} · 未变 {same}")
    if args.dry_run:
        print("[sync] --dry-run，未提交")
        return 0
    if not written and not removed:
        print("[sync] 无变化，不提交")
        return 0

    git("add", "-A", cwd=dest)
    msg = args.message or "同步主仓"
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", msg, cwd=dest)
    print(f"[sync] 已提交：{msg}")

    if args.push:
        git("push", "origin", "HEAD:main", cwd=dest)
        print("[sync] 已推送 origin/main")
    else:
        print("[sync] 未推送（加 --push 才推）")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
