"""本地合成引擎约定。主进程只查文件和元数据，不导入任何推理库。"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from . import config


class Model(Protocol):
    """每个引擎提供自己的下载器、路径、完整性检查和工作进程环境。"""
    script: str
    estimate: int

    def home(self) -> Path: ...
    def ready(self) -> bool: ...
    def size(self) -> int: ...
    def worker_env(self) -> dict[str, str]: ...


class GlmModel:
    script = "fetch_model.py"
    estimate = int(8.3 * 1024**3)

    def home(self):
        from pipeline import fetch_model
        return fetch_model.resolve_home(None)

    def ready(self):
        from pipeline import fetch_model
        home = self.home()
        return (fetch_model.weights_ready(home / "weights/glm_tts")
                and fetch_model.code_ready(home / "code_glm"))

    def size(self):
        from pipeline import fetch_model
        home = self.home()
        return (fetch_model.dir_bytes(home / "weights/glm_tts")
                + fetch_model.dir_bytes(home / "code_glm", skip_top=("ckpt",)))

    def worker_env(self):
        return {"TERRASTORY_GLM_HOME": str(self.home())}


@dataclass(frozen=True)
class Engine:
    key: str
    title: str
    worker: str                   # 独立进程，接受 gen_chapter 的参数和进度协议
    model: Model                  # 下载脚本接受 --home，输出 PROGRESS JSON
    external: Callable[[], Path | None]
    required: tuple[str, ...]

    @property
    def directory(self):
        return config.ENGINE_ROOT / self.key

    def manifest(self):
        path = Path(__file__).with_name(f"engine-{self.key}.json")
        if not path.is_file():
            return None
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest["engine"] != self.key or not manifest["parts"]:
            raise ValueError("配音组件清单不匹配")
        return manifest

    def installation_record(self, folder: Path) -> dict | None:
        """识别旧版安装器的 format 1 标记，归属判断不绑定当前版本。"""
        path = folder / "installed.json"
        try:
            if folder.is_symlink() or folder.is_junction() or path.is_symlink():
                return None
            marker = json.loads(path.read_bytes())
            if (not isinstance(marker, dict) or marker.get("engine") != self.key
                    or marker.get("format") != 1 or not isinstance(marker.get("version"), str)
                    or not marker["version"]):
                return None
            parts = marker.get("parts")
            if isinstance(parts, list) and parts and all(
                    isinstance(p, str) and re.fullmatch("[0-9a-f]{64}", p) for p in parts):
                return marker
        except (OSError, ValueError):
            pass
        return None

    def interpreter_paths(self):
        app = os.path.relpath(config.ROOT, self.directory)
        return ("python312.zip", ".", app, "Lib\\site-packages", "import site")

    def installation_problem(self, folder: Path | None = None) -> str | None:
        """只读检查，按组件清单而非应用版本判断。临时目录和备份的 ._pth 均以最终位置为准。"""
        folder = folder or self.directory
        marker = self.installation_record(folder)
        if not marker:
            return "installed.json 缺失或安装记录无效"
        try:
            manifest = self.manifest()
            if not manifest:
                return f"缺少 engine-{self.key}.json"
            if marker["version"] != manifest["version"]:
                return f"installed.json 的环境版本不符，需要 {manifest['version']}"
            parts = manifest["parts"]
            if len(marker["parts"]) != len(parts):
                return "installed.json 的分片数量不符"
            for sha, part in zip(marker["parts"], parts):
                if sha != part["sha256"]:
                    return f"installed.json 中 {part['name']} 的 SHA-256 与内置清单不符"
            if "bytes" in marker and marker["bytes"] != manifest["installedBytes"]:
                return "installed.json 的组件大小与内置清单不符"
        except (KeyError, TypeError, ValueError, OSError):
            return f"无法读取 engine-{self.key}.json"
        for rel in ("python.exe", "python312.dll", "python312.zip", "python312._pth",
                    *(f"Lib/site-packages/{f}" for f in self.required)):
            try:
                info = (folder / rel).lstat()
            except OSError:
                return f"缺少关键文件 {rel}"
            if not stat.S_ISREG(info.st_mode) or (not info.st_size and not rel.endswith(".py")):
                return f"缺少关键文件 {rel}"
        try:
            def normalize(s):
                return os.path.normcase(os.path.normpath(s.replace("\\", "/")))

            entries = (folder / "python312._pth").read_text(encoding="utf-8-sig").splitlines()
            paths = {normalize(s.strip()) for s in entries if s.strip()}
            if all(normalize(s) in paths for s in self.interpreter_paths()):
                return None
        except (OSError, ValueError):
            pass
        return "python312._pth 无法读取或缺少程序路径"

    def installed(self, folder=None):
        return self.installation_problem(folder) is None

    def python(self):
        if self.installed():
            return self.directory / "python.exe"
        return self.external()

    def command(self):
        python = self.python()
        if not python:
            raise RuntimeError("请先在下载管理中安装配音运行环境")
        return [str(python), "-u", "-m", self.worker]


def _glm_external():
    # 兼容源码环境和已带依赖的旧整包。轻量版主解释器不满足此条件。
    exe = config.PY_GLM
    root = exe.parent.parent if exe.parent.name.lower() == "scripts" else exe.parent
    if exe.is_file() and all((root / "Lib/site-packages" / name / "__init__.py").is_file()
                             for name in ("torch", "transformers", "torchaudio")):
        return exe
    return None


# 新引擎提供自己的 worker、模型准备脚本和运行环境清单。未实现的引擎不出现在 UI。
GLM = Engine("glm", "GLM-TTS", "terrastory.gen_chapter", GlmModel(), _glm_external,
             ("torch/__init__.py", "torchaudio/__init__.py", "transformers/__init__.py",
              "torch/lib/torch_cuda.dll", "tn/__init__.py"))
ENGINES = {GLM.key: GLM}
ACTIVE = GLM
