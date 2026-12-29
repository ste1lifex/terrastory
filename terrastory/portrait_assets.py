"""查找普通演出的本地立绘和表情。"""
from __future__ import annotations

from functools import lru_cache
import io
from pathlib import Path
import re

from PIL import Image

from . import config


_PATH = re.compile(r"characters/([A-Za-z0-9_#$-]{1,100})/([A-Za-z0-9_#$-]{1,140})\.png")
RESERVED = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:LPT|COM)[1-9]", re.I)
_MAX_BYTES = 32 * 1024 * 1024


def valid_path(path: str) -> bool:
    m = _PATH.fullmatch(path) if isinstance(path, str) else None
    return bool(m and not any(RESERVED.fullmatch(part) for part in m.groups()))


def expression_path(meta: dict, item: dict) -> str | None:
    """整张差分走普通立绘逻辑。只有同一组的合规叠加图才需要第二个请求。"""
    groups = meta.get("groups")
    i = item.get("group")
    if (item.get("image") or not isinstance(groups, list) or type(i) is not int
            or not 0 <= i < len(groups)):
        return None
    desc = groups[i]
    if not isinstance(desc, dict) or desc.get("mode") != "face_overlay":
        return None
    rect = desc.get("faceRect")
    if (not isinstance(rect, dict) or any(type(rect.get(k)) is not int for k in "xywh")
            or not (0 <= rect["x"] < 8192 and 0 <= rect["y"] < 8192
                    and 0 < rect["w"] <= 2048 and 0 < rect["h"] <= 2048)):
        return None
    base, face = desc.get("base"), item.get("face")
    if not isinstance(base, str) or not isinstance(face, str):
        return None
    if base.casefold() == face.casefold() or base.partition("/")[0].lower() != face.partition("/")[0].lower():
        return None
    path = f"characters/{face}.png"
    if valid_path(path) and valid_path(f"characters/{base}.png"):
        return path
    return None


def valid_png_bytes(raw: bytes) -> bool:
    """脸片可以很小，校验 PNG 结构和 CRC，不按整张立绘的大小下限过滤。"""
    if len(raw) > _MAX_BYTES or not raw.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        return False
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if max(image.size) > 8192 or image.is_animated:
                return False
            image.verify()
        return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


@lru_cache(maxsize=32768)
def _verified(path: Path, mtime_ns: int, size: int, ctime_ns: int) -> bool:
    # 全量清单有数 GB。大立绘只读首尾，完整 CRC 校验留在下载阶段。
    if size > 256 * 1024:
        with path.open("rb") as stream:
            header = stream.read(24)
            stream.seek(-12, 2)
            return (header.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                    and stream.read() == b"\x00\x00\x00\x00IEND\xaeB\x60\x82")
    return valid_png_bytes(path.read_bytes())


def valid_png(path: Path) -> bool:
    try:
        stat = path.stat()
        return (0 < stat.st_size <= _MAX_BYTES
                and _verified(path, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns))
    except OSError:
        return False


def projects_dir(project: Path | None = None) -> Path:
    base = config.ROOT if project is None else project
    if base.name == "app" and (base.parent / "runtime/python").is_dir():
        base = base.parent
    return base / "creations"


def _candidates(assets: Path):
    # data 本身可为用户指定的目录联接。其余目录和私有作品目录不能经链接逃逸。
    yield assets
    if assets == config.DATA / "assets":
        root = projects_dir()
    elif assets.name == "assets" and assets.parent.name == "data":
        root = projects_dir(assets.parent.parent)
    else:
        return
    if not root.is_symlink() and not root.is_junction():
        yield root / "assets"
        yield root / "expressions"


def find_portrait(path: str, *, assets: Path | None = None) -> Path | None:
    """按统一优先级查找，只允许读取 characters/组名/文件.png。"""
    if not valid_path(path):
        return None
    _, group, name = path.split("/")
    for root in _candidates(assets if assets is not None else config.DATA / "assets"):
        f = root / "characters" / group / name
        try:
            if not f.is_file():
                continue
            if any(p.is_symlink() or p.is_junction() for p in (root, f.parent.parent, f.parent, f)):
                continue
            if valid_png(f):
                return f
        except OSError:
            continue
    return None
