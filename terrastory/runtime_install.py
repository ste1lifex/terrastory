"""按主程序内置清单安装引擎。分片可断点续传，全部验证后才切换解释器。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

import requests

from . import config
from .engines import Engine

BLOCK = 1024 * 1024


class InstallError(Exception):
    pass


def sizes(manifest):
    if not manifest:
        return 0, 0
    return sum(p["bytes"] for p in manifest["parts"]), manifest["installedBytes"]


def _safe_child(parent: Path, name: str):
    p = parent / name
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) or parent.is_symlink() or parent.is_junction()
            or p.is_symlink() or p.is_junction() or p.resolve().parent != parent.resolve()):
        raise InstallError(f"组件目录或文件路径异常：{name}")
    return p


def _chunks(base, part, local, offset):
    if local is not None:
        with local.open("rb") as source:
            source.seek(offset)
            while block := source.read(BLOCK):
                yield block
        return
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    with requests.get(base + part["name"], headers=headers, stream=True, timeout=(10, 25)) as r:
        if r.status_code in (404, 410):
            name = part["name"]
            archive = re.sub(r"(?i)(\.zip)\.\d+$", r"\1", name)
            choice = ("选择完整的 " + archive + "，无需解压。" if archive.lower().endswith(".zip")
                      else "选择当前版本的完整环境压缩包，无需解压。")
            raise InstallError(f"配音环境分片 {name} 暂不可用（HTTP {r.status_code}）。"
                               "可点「导入环境 ZIP」，" + choice)
        r.raise_for_status()
        if r.status_code == 206:
            if not r.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                raise InstallError("服务器返回的分片起点不正确，请重试")
        elif r.status_code == 200:
            if offset:
                yield None  # 服务器不支持 Range，从当前分片的起点覆盖
        else:
            raise InstallError(f"下载服务返回 HTTP {r.status_code}")
        yield from r.iter_content(BLOCK)


def _local_error(source, reason):
    return InstallError(f"本地分片 {source.name} {reason}。请替换 downloads 中的这个文件，"
                        "或手动移走后再点击安装以联网下载。")


def _assemble(manifest, folder, path, progress, check):
    total, _ = sizes(manifest)
    parts = manifest["parts"]
    with path.open("r+b" if path.exists() else "w+b") as output:
        start = 0
        for i, part in enumerate(parts, 1):
            check()
            source = _safe_child(folder, part["name"])
            length = part["bytes"]
            phase = f"校验分片 {i}/{len(parts)}"
            progress(phase, start, total)
            output.seek(start)
            size = 0
            digest = hashlib.sha256()
            while size < length:
                check()
                block = output.read(min(BLOCK, length - size))
                if not block:
                    break
                digest.update(block)
                size += len(block)
            if size == length and digest.hexdigest() == part["sha256"]:
                start += length
                continue
            # 手动分片可能已被用户替换。不要把旧的断点字节拼到新文件上。
            local = source if source.exists() else None
            if local is not None:
                if not local.is_file() or local.stat().st_size != length:
                    raise _local_error(local, f"大小不符（应为 {length} 字节）")
                output.seek(start)
                output.truncate()
                size = 0
                digest = hashlib.sha256()
            if size < length:
                phase = ("导入本地分片" if local is not None else "下载运行环境") + f" {i}/{len(parts)}"
                progress(phase, start + size, total)
                for block in _chunks(manifest["base"], part, local, size):
                    check()
                    if block is None:
                        size = 0
                        digest = hashlib.sha256()
                        output.seek(start)
                        output.truncate()
                        continue
                    if size + len(block) > length:
                        output.truncate(start)
                        if local is not None:
                            raise _local_error(local, "长度异常")
                        raise InstallError(f"{part['name']} 长度异常，请重新下载该分片")
                    digest.update(block)
                    output.write(block)
                    size += len(block)
                    progress(phase, start + size, total)
            if size < length:
                if local is not None:
                    raise _local_error(local, "未下载完整")
                raise InstallError(f"{part['name']} 未下载完整，请检查来源后继续")
            if digest.hexdigest() != part["sha256"]:
                output.truncate(start)
                if local is not None:
                    raise _local_error(local, "SHA-256 不匹配")
                raise InstallError(f"{part['name']} SHA-256 不匹配，已拦截。请检查来源后重试")
            start += length
        output.truncate(total)


def _extract(archive, target, manifest, progress, check, engine):
    total = manifest["installedBytes"]
    written = 0
    with zipfile.ZipFile(archive) as z:
        files = z.infolist()
        if len(files) != manifest["files"] or sum(f.file_size for f in files) != total:
            raise InstallError("运行环境文件数或大小与内置清单不符")
        for info in files:
            check()
            dst = target / info.filename
            if ("\\" in info.filename or ":" in info.filename or ".." in info.filename.split("/")
                    or not dst.resolve().is_relative_to(target.resolve())):
                raise InstallError("压缩包包含无效的文件路径")
            dst.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, dst.open("xb") as out:
                while block := src.read(BLOCK):
                    check()
                    out.write(block)
                    written += len(block)
                    progress("解压并检查运行环境", written, total)
    # 独立解释器使用相对路径，便携目录整体搬家后也能定位产品代码。
    pth = target / "python312._pth"
    if not pth.is_file():
        raise InstallError("组件缺少解释器路径配置 python312._pth")
    pth.write_text("\n".join(engine.interpreter_paths()) + "\n", encoding="utf-8")
    (target / "installed.json").write_text(json.dumps({
        "engine": manifest["engine"], "version": manifest["version"], "format": 1,
        "bytes": total, "parts": [p["sha256"] for p in manifest["parts"]],
    }), encoding="utf-8")


def _managed_paths(engine):
    parent = config.ENGINE_ROOT
    active = _safe_child(parent, engine.key)
    old = _safe_child(parent, engine.key + ".previous")
    for folder in (active, old):
        if folder.exists() and not engine.installation_record(folder):
            raise InstallError(f"{folder.name}/installed.json 缺失或无效，无法确认归属，请先移走该目录")
    return active, old


def _recover(engine, active, old):
    """仅显式安装时恢复中断的切换。检查就绪状态不会写盘。"""
    if not old.exists() or engine.installed(active) or not engine.installed(old):
        return False
    if not active.exists():
        old.rename(active)
        return True
    # 新目录损坏时先留存，恢复失败也不会清掉任意一份。
    damaged = _safe_child(config.ENGINE_ROOT, engine.key + ".interrupted")
    if damaged.exists():
        raise InstallError(f"已存在 {damaged.name}，请先移走该目录")
    active.rename(damaged)
    try:
        old.rename(active)
    except OSError:
        damaged.rename(active)
        raise
    damaged.rename(old)
    return True


def _switch(engine, staging):
    problem = engine.installation_problem(staging)
    if problem:
        raise InstallError(f"运行环境校验失败（{problem}），保留原安装")
    active, old = _managed_paths(engine)
    _recover(engine, active, old)
    had_active = active.exists()
    if had_active:
        if old.exists():
            shutil.rmtree(old)
        active.rename(old)
    try:
        staging.rename(active)
    except OSError:
        if had_active and old.exists() and not active.exists():
            old.rename(active)
        raise
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)


def _verify_import(source, manifest, progress, check):
    """网盘 ZIP 是各分片按顺序拼合的原始字节，沿用相同的校验值。"""
    total, _ = sizes(manifest)
    source.seek(0)
    done = 0
    for part in manifest["parts"]:
        digest = hashlib.sha256()
        remaining = part["bytes"]
        while remaining:
            check()
            block = source.read(min(remaining, BLOCK))
            if not block:
                raise InstallError(f"环境 ZIP 未下载完整（{part['name']}），请重新下载")
            digest.update(block)
            remaining -= len(block)
            done += len(block)
            progress("校验本地环境包", done, total)
        if digest.hexdigest() != part["sha256"]:
            raise InstallError(f"环境 ZIP 中 {part['name']} 的 SHA-256 不匹配，请检查版本或重新下载")
    if source.read(1):
        raise InstallError("环境 ZIP 大小与当前版本不符")


def install(engine: Engine, progress, check, *, source=None):
    check()
    manifest = engine.manifest()
    if not manifest:
        raise InstallError("当前版本没有配音运行环境清单")
    total, raw = sizes(manifest)
    root = config.ENGINE_ROOT
    root.mkdir(parents=True, exist_ok=True)
    active, old = _managed_paths(engine)
    if source is None and _recover(engine, active, old):
        progress("已恢复上次安装的配音环境", total, total)
        return
    archive = source
    if source is not None:
        if shutil.disk_usage(root).free < raw + 128 * BLOCK:
            raise InstallError("请为解压运行环境预留约 5 GB")
        _verify_import(source, manifest, progress, check)
    else:
        folder = _safe_child(root, "downloads")
        folder.mkdir(exist_ok=True)
        archive = _safe_child(folder, f"{engine.key}-{manifest['version']}.part")
        partial = archive.stat().st_size if archive.is_file() else 0
        if shutil.disk_usage(root).free < raw + max(0, total - partial) + 128 * BLOCK:
            raise InstallError("解压空间不足，请为运行环境预留约 8 GB 后重试")
        try:
            _assemble(manifest, folder, archive, progress, check)
        except requests.RequestException as exc:
            reason = f"HTTP {exc.response.status_code}" if exc.response is not None else type(exc).__name__
            raise InstallError(f"运行环境下载失败（{reason}）。可重试或点击「导入环境 ZIP」安装网盘版。") from exc
    check()
    with tempfile.TemporaryDirectory(dir=root, prefix=".install-") as temp:
        staging = Path(temp) / engine.key
        staging.mkdir()
        _extract(archive, staging, manifest, progress, check, engine)
        check()
        _switch(engine, staging)
    if source is None:
        archive.unlink(missing_ok=True)


def uninstall(engine: Engine):
    active = _safe_child(config.ENGINE_ROOT, engine.key)
    if not engine.installation_record(active):
        raise InstallError("只能卸载由本程序安装的配音环境")
    with tempfile.TemporaryDirectory(dir=config.ENGINE_ROOT, prefix=".remove-") as trash:
        active.rename(Path(trash) / engine.key)
