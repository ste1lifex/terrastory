"""构建可选的 GLM 运行环境。只读发行包依赖，不加载模型或调用 CUDA。"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

if __package__:
    from . import build_pack as pack
else:
    import build_pack as pack

PART = 1024 ** 3
BLOCK = 1024 ** 2


def package(runtime: Path, out: Path, version: str, part_size: int = PART) -> dict:
    """固定 ZIP 时间戳和文件顺序。每个分片的摘要随主程序发布。"""
    name = f"terrastory-glm-win-x64-v{version}.zip"
    archive = runtime.parent / name
    raw = count = 0
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
        for file in sorted(runtime.rglob("*")):
            if not file.is_file() or file.suffix.lower() in (".pyc", ".pyo"):
                continue
            rel = file.relative_to(runtime).as_posix()
            info = zipfile.ZipInfo(rel)
            info.compress_type = zipfile.ZIP_DEFLATED
            info._compresslevel = 2
            info.file_size = file.stat().st_size
            with file.open("rb") as src, z.open(info, "w") as dest:
                shutil.copyfileobj(src, dest, BLOCK)
            raw += info.file_size
            count += 1
            if count % 3000 == 0 or info.file_size >= 100 * BLOCK:
                print(f"{count} files / {pack.human(raw)}  {rel}", flush=True)
    parts = []
    with archive.open("rb") as src:
        while src.tell() < archive.stat().st_size:
            filename = f"{name}.{len(parts)+1:03d}"
            sha = hashlib.sha256()
            with (out / filename).open("xb") as dst:
                while dst.tell() < part_size:
                    buf = src.read(min(BLOCK, part_size - dst.tell()))
                    if not buf:
                        break
                    sha.update(buf)
                    dst.write(buf)
                parts.append({"name": filename, "bytes": dst.tell(), "sha256": sha.hexdigest()})
    return {"engine": "glm", "version": version, "platform": "win32-x64",
            "python": pack.PY_VER, "installedBytes": raw, "files": count,
            "base": f"https://github.com/ste1lifex/terrastory/releases/download/v{version}/",
            "parts": parts}


def main():
    out = pack.OUT / f"engine-glm-v{pack.VERSION}"
    if out.exists():
        raise SystemExit(f"已存在 {out}，请先归档，避免覆盖已发布的组件。")
    pack.OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=pack.OUT, prefix="engine-build-") as tmp:
        tree = Path(tmp)
        pack.build_python(tree)
        deps = pack.copy_site_packages(tree, "full")
        pack.copy_glm_tn_shim(tree, "full")
        pack.copy_vc_runtime(tree)
        runtime = tree / "runtime/python"
        for file in ("python.exe", "python312._pth", "Lib/site-packages/torch/__init__.py",
                     "Lib/site-packages/torchaudio/__init__.py", "Lib/site-packages/tn/__init__.py"):
            if not (runtime / file).is_file():
                raise SystemExit(f"运行环境不完整，缺少 {file}")
        staging = tree / "parts"
        staging.mkdir()
        manifest = package(runtime, staging, pack.VERSION)
        manifest["packages"] = deps["dists"]
        (staging / "engine-glm.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        staging.rename(out)
        print(f"已生成 {out}，请将 engine-glm.json 复制到 terrastory/ 后再构建轻量包。")


if __name__ == "__main__":
    main()
