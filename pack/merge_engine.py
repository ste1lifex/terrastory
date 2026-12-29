"""将同版 GitHub 分片还原为单个网盘 ZIP，写出前核对内置摘要。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import zipfile
from pathlib import Path


def merge(manifest: dict, folder: Path) -> Path:
    parts = manifest["parts"]
    output = folder / parts[0]["name"].removesuffix(".001")
    if not output.name.endswith(".zip") or output.exists():
        raise ValueError(f"请确认输出文件名，已有文件不会覆盖 {output}")
    sha = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        archive = Path(tmp) / output.name
        with archive.open("xb") as dst:
            for i, part in enumerate(parts, 1):
                if part["name"] != f"{output.name}.{i:03d}":
                    raise ValueError("分片名称或顺序异常")
                path = folder / part["name"]
                digest = hashlib.sha256()
                with path.open("rb") as src:
                    while block := src.read(1024**2):
                        digest.update(block)
                        sha.update(block)
                        dst.write(block)
                if path.stat().st_size != part["bytes"] or digest.hexdigest() != part["sha256"]:
                    raise ValueError(f"{path.name} 校验失败")
                print(path.name, "OK", flush=True)
        with zipfile.ZipFile(archive) as z:
            if len(z.infolist()) != manifest["files"] or sum(x.file_size for x in z.infolist()) != manifest["installedBytes"]:
                raise ValueError("文件数量或大小不符")
        archive.rename(output)
    print(sha.hexdigest(), output.name, flush=True)
    return output


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    spec = json.loads((root / "terrastory/engine-glm.json").read_bytes())
    merge(spec, root / "_pack" / ("engine-glm-v" + spec["version"]))
