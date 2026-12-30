#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""下载 GLM-TTS 配音模型（权重 + 推理代码），供「准备」页的模型项调用。

    python pipeline/fetch_model.py                 # 默认下载到 config.GLM_HOME
    python pipeline/fetch_model.py --check         # 只体检（0=齐，2=缺）
    python pipeline/fetch_model.py --home D:\\glm   # 指定目录（测试 / 自定义安装）
    python pipeline/fetch_model.py --workers 3 --max-mbps 80
    python pipeline/fetch_model.py --force-code    # 代码已有也重下

下载源
------
权重（约 8.3 GB，两个源文件树一致）：
  1. ModelScope（国内优先）
     https://modelscope.cn/models/ZhipuAI/GLM-TTS
     文件 API: https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo/files?Revision=master&Recursive=true
     下载:     https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo?Revision=master&FilePath=<path>
  2. HuggingFace
     https://huggingface.co/zai-org/GLM-TTS
     文件 API: https://huggingface.co/api/models/zai-org/GLM-TTS/tree/main?recursive=true
     下载:     https://huggingface.co/zai-org/GLM-TTS/resolve/main/<path>
  3. HuggingFace 镜像（2 失败时）
     https://hf-mirror.com/zai-org/GLM-TTS/resolve/main/<path>

推理代码（几十 MB，GitHub zipball）：
  https://codeload.github.com/zai-org/GLM-TTS/zip/refs/heads/main
  https://github.com/zai-org/GLM-TTS/archive/refs/heads/main.zip
  https://ghproxy.net/https://github.com/zai-org/GLM-TTS/archive/refs/heads/main.zip

落到哪
------
``<home>/weights/glm_tts`` 与 ``<home>/code_glm``，并在 code_glm 下建 ckpt
junction 指向权重目录（gen_chapter 的 glmtts_inference 按相对 ckpt/ 载入）。

home 解析顺序：``--home`` > 环境变量 ``TERRASTORY_GLM_HOME`` > ``config.GLM_HOME``
（源码版指向开发机已有模型；打包版被 build_pack 改写成 ``<包根>/_extra/glm``），
``config.GLM_HOME`` 不存在时退回 ``config.COMMUTING/glm``。

进度
----
每 0.7 秒打印一行 ``PROGRESS {json}``（percent / done / total / speed / phase），
给 ``terrastory/setup.py`` 解析；人看的日志以 ``[model]`` 开头。取消（Ctrl+C 或
被父进程杀树）时退出码 130，已下载的 ``.part`` 留着，下次断点续传。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import uuid
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from terrastory import config  # noqa: E402
except Exception:  # pragma: no cover —— 单独拷出来跑时也允许
    config = None  # type: ignore[assignment]

if __name__ == "__main__" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

MB = 1024 ** 2
GB = 1024 ** 3
UA = "TerraStory/0.1 (+https://github.com/)"

MODEL_SOURCES = (
    {
        "name": "ModelScope",
        "kind": "modelscope",
        "files": "https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo/files?Revision=master&Recursive=true",
        "file": "https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo?Revision=master&FilePath={path}",
        "page": "https://modelscope.cn/models/ZhipuAI/GLM-TTS",
    },
    {
        "name": "HuggingFace",
        "kind": "huggingface",
        "files": "https://huggingface.co/api/models/zai-org/GLM-TTS/tree/main?recursive=true",
        "file": "https://huggingface.co/zai-org/GLM-TTS/resolve/main/{path}",
        "page": "https://huggingface.co/zai-org/GLM-TTS",
    },
    {
        "name": "HuggingFace 镜像",
        "kind": "huggingface",
        "files": "https://hf-mirror.com/api/models/zai-org/GLM-TTS/tree/main?recursive=true",
        "file": "https://hf-mirror.com/zai-org/GLM-TTS/resolve/main/{path}",
        "page": "https://hf-mirror.com/zai-org/GLM-TTS",
    },
)

CODE_SOURCES = (
    "https://codeload.github.com/zai-org/GLM-TTS/zip/refs/heads/main",
    "https://github.com/zai-org/GLM-TTS/archive/refs/heads/main.zip",
    "https://ghproxy.net/https://github.com/zai-org/GLM-TTS/archive/refs/heads/main.zip",
)

WEIGHT_KEYS = (
    "flow/flow.pt",
    "flow/config.yaml",
    "hift/hift.pt",  # 应用使用 24 kHz，实际由 HiFT 合成
    "llm/config.json",
    "llm/model.safetensors.index.json",
    "llm/model-00001-of-00002.safetensors",
    "llm/model-00002-of-00002.safetensors",
    "speech_tokenizer/model.safetensors",
    "speech_tokenizer/config.json",
    "speech_tokenizer/preprocessor_config.json",
    "vq32k-phoneme-tokenizer/tokenizer_config.json",
    "vq32k-phoneme-tokenizer/tokenization_chatglm.py",
    "vocos2d/generator_jit.ckpt",
    "vq32k-phoneme-tokenizer/tokenizer.model",
)
CODE_EST = 60 * MB
# 防止断点文件或缓存撑大目录，掩盖截断的大文件。最终下载仍按服务端逐文件大小校验。
MIN_BYTES = {
    "flow/flow.pt": 800 * MB,
    "hift/hift.pt": 70 * MB,
    "llm/model-00001-of-00002.safetensors": 4500 * MB,
    "llm/model-00002-of-00002.safetensors": 1100 * MB,
    "speech_tokenizer/model.safetensors": 1500 * MB,
    "vocos2d/generator_jit.ckpt": 50 * MB,
    "frontend/campplus.onnx": 20 * MB,
}
CODE_KEYS = (
    "glmtts_inference.py", "frontend/campplus.onnx", "llm/glmtts.py",
    "flow/flow.py", "flow/dit.py", "flow/modules.py",
    "cosyvoice/cli/frontend.py", "cosyvoice/hifigan_cosy2/f0_predictor.py",
    "cosyvoice/hifigan_cosy2/generator.py", "cosyvoice/transformer/activation.py",
    "cosyvoice/utils/common.py", "cosyvoice/utils/frontend_utils.py", "cosyvoice/utils/mask.py",
    "utils/audio.py", "utils/block_mask_util.py", "utils/file_utils.py",
    "utils/glm_g2p.py", "utils/hift_util.py", "utils/seed_util.py", "utils/tts_model_util.py",
    "utils/vocos_util.py", "utils/whisper_models/configuration_whisper.py",
    "utils/whisper_models/modeling_whisper.py", "utils/yaml_util.py",
)

_STOP = threading.Event()
_PRINT_LOCK = threading.Lock()


# ---------------------------------------------------------------- 输出
def log(msg: str = "") -> None:
    with _PRINT_LOCK:
        print(msg, flush=True)


def emit(**kw) -> None:
    with _PRINT_LOCK:
        print("PROGRESS " + json.dumps(kw, ensure_ascii=False), flush=True)


def human(n: float) -> str:
    n = float(max(0.0, n or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return "0 B"


# ---------------------------------------------------------------- 路径
def resolve_home(arg: str | None) -> Path:
    if arg:
        return Path(arg).expanduser().resolve()
    env = os.environ.get("TERRASTORY_GLM_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if config is not None:
        home = config.GLM_HOME
        if not home.exists():
            home = config.COMMUTING / "glm"
        return Path(home)
    return ROOT / "_extra" / "glm"


def dir_bytes(path: Path, skip_top: tuple[str, ...] = ()) -> int:
    if not path.exists():
        return 0
    total = 0
    for base, dirs, names in os.walk(path):
        if Path(base) == path and skip_top:
            dirs[:] = [d for d in dirs if d not in skip_top]
        for name in names:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _files_present(folder: Path, keys: tuple[str, ...]) -> bool:
    try:
        for rel in keys:
            p = folder / rel
            if not p.is_file() or p.stat().st_size < MIN_BYTES.get(rel, 1):
                return False
    except OSError:
        return False
    return True


def weights_ready(weights: Path) -> bool:
    return _files_present(weights, WEIGHT_KEYS)


def code_files_ok(code: Path) -> bool:
    return _files_present(code, CODE_KEYS)


def _linked_to(link: Path, weights: Path) -> bool:
    try:
        return weights.is_dir() and link.samefile(weights)
    except (OSError, RuntimeError):
        return False


def code_ready(code: Path) -> bool:
    return code_files_ok(code) and _linked_to(code / "ckpt", code.parent / "weights/glm_tts")


# ---------------------------------------------------------------- HTTP
def http_json(url: str, timeout: float = 30.0) -> dict | list:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def list_files(source: dict) -> list[dict]:
    """→ [{"path": "llm/xxx", "size": 123}]，按体积从大到小。"""
    data = http_json(source["files"])
    out: list[dict] = []
    if source["kind"] == "modelscope":
        for f in (data.get("Data") or {}).get("Files") or []:
            path = str(f.get("Path") or f.get("Name") or "")
            size = int(f.get("Size") or 0)
            if not path or size <= 0 or "/" not in path and size == 0:
                continue
            if path.startswith("."):
                continue
            out.append({"path": path, "size": size})
    else:
        for f in data if isinstance(data, list) else []:
            if f.get("type") != "file":
                continue
            path = str(f.get("path") or "")
            size = int(f.get("size") or 0)
            if not path or path.startswith("."):
                continue
            out.append({"path": path, "size": size})
    out.sort(key=lambda x: -x["size"])
    return out


class Limiter:
    """并发限速：所有 worker 合计不超过 --max-mbps。"""

    def __init__(self, mbps: float) -> None:
        self.rate = max(0.0, float(mbps)) * MB      # bytes/s
        self.lock = threading.Lock()
        self.next_t = time.monotonic()

    def throttle(self, n: int) -> None:
        if self.rate <= 0 or n <= 0:
            return
        with self.lock:
            now = time.monotonic()
            self.next_t = max(now, self.next_t) + n / self.rate
            delay = self.next_t - now
        if delay > 0 and not _STOP.is_set():
            time.sleep(delay)


# ---------------------------------------------------------------- 进度
class Meter:
    """从盘上算已下载字节（.part + 已完成的文件），避免多线程计数漂移。"""

    def __init__(self, weights: Path, files: list[dict], total: int) -> None:
        self.weights = weights
        self.files = files
        self.total = max(1, int(total))
        self.phase = "准备下载"
        self.current = ""
        self.lock = threading.Lock()
        self._done = 0
        self._at = time.time()
        self.speed = 0.0

    def done_bytes(self) -> int:
        total = 0
        for f in self.files:
            dest = self.weights / f["path"]
            part = dest.with_name(dest.name + ".part")
            try:
                if dest.is_file():
                    total += min(dest.stat().st_size, f["size"])
                elif part.is_file():
                    total += min(part.stat().st_size, f["size"])
            except OSError:
                pass
        return total

    def tick(self) -> None:
        now = time.time()
        done = self.done_bytes()
        with self.lock:
            dt = max(1e-6, now - self._at)
            inst = max(0.0, (done - self._done) / dt)
            self.speed = inst if self.speed <= 0 else self.speed * 0.6 + inst * 0.4
            self._done, self._at = done, now
            pct = min(99.9, done * 100.0 / self.total) if self.total else 0.0
            phase = self.phase + (f" · {self.current}" if self.current else "")
            emit(done=done, total=self.total, percent=round(pct, 2),
                 speed=round(self.speed, 1), phase=phase)

    def finish(self) -> None:
        with self.lock:
            pct = 100.0
            emit(done=self.total, total=self.total, percent=pct,
                 speed=0.0, phase="完成")


class Reporter:
    def __init__(self, meter: Meter) -> None:
        self.meter = meter
        self.stop = threading.Event()

    def __enter__(self) -> "Reporter":
        def loop() -> None:
            while not self.stop.wait(0.7):
                try:
                    self.meter.tick()
                except OSError:
                    pass
        self.thread = threading.Thread(target=loop, name="ts-model-progress", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join(timeout=3)


# ---------------------------------------------------------------- 下载一个文件
def _fetch_once(url: str, dest: Path, size: int, limiter: Limiter) -> None:
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink(missing_ok=True)
        have = 0
    if have == size:
        os.replace(part, dest)                 # 上次写完还没来得及改名
        return
    headers = {"User-Agent": UA}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        if have and getattr(r, "status", 200) != 206:
            have = 0                       # 服务端不认 Range：从头下
        mode = "ab" if have else "wb"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(part, mode) as fh:
            while not _STOP.is_set():
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                limiter.throttle(len(chunk))
    if _STOP.is_set():
        raise KeyboardInterrupt()
    got = part.stat().st_size
    if got != size:
        raise IOError(f"大小不符：{got} / {size}")
    os.replace(part, dest)


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="/")


def download_one(rel: str, dest: Path, size: int, sources: list[dict],
                 limiter: Limiter, retries: int = 4) -> None:
    last = ""
    for attempt in range(retries + 1):
        for src in sources:
            if _STOP.is_set():
                raise KeyboardInterrupt()
            url = src["file"].format(path=_q(rel))
            try:
                _fetch_once(url, dest, size, limiter)
                return
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001 —— 换源 / 重试
                last = f"{src['name']}: {type(e).__name__}: {e}"
                log(f"  ! {rel} ← {src['name']} 失败：{type(e).__name__}: {e}")
        if attempt < retries:
            wait = min(20, 2 * (2 ** attempt))
            log(f"  ↻ 第 {attempt + 1} 次重试 {rel}（{wait}s 后，已下载的保留）")
            _STOP.wait(wait)
    raise IOError(f"{rel} 下载失败（{last}）")


# ---------------------------------------------------------------- 代码 zip
def _download_code_zip(dest_zip: Path, limiter: Limiter) -> None:
    last = ""
    for url in CODE_SOURCES:
        if _STOP.is_set():
            raise KeyboardInterrupt()
        part = dest_zip.with_name(dest_zip.name + ".part")
        try:
            # zip 不走断点续传：每次从头下（60 MB 量级，简单可靠）
            part.unlink(missing_ok=True)
            log(f"  取代码：{url}")
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as fh:
                while not _STOP.is_set():
                    chunk = r.read(1024 * 512)
                    if not chunk:
                        break
                    fh.write(chunk)
                    limiter.throttle(len(chunk))
            if _STOP.is_set():
                raise KeyboardInterrupt()
            with zipfile.ZipFile(part) as zf:
                bad = zf.testzip()
                if bad:
                    raise IOError(f"zip 内文件损坏：{bad}")
            os.replace(part, dest_zip)
            return
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            last = f"{url}: {type(e).__name__}: {e}"
            log(f"  ! 代码源失败（{type(e).__name__}: {e}），换下一个")
    raise IOError(f"代码下载失败（{last}）")


def install_code(home: Path, limiter: Limiter, force: bool = False) -> None:
    code = home / "code_glm"
    if code_files_ok(code) and not force:
        log(f"[model] 推理代码已存在：{code}")
        return
    # 新包先在独立目录中检查。旧目录（含用户文件和 ckpt 联接）原样保留。
    with tempfile.TemporaryDirectory(dir=home, prefix="_code_zip-") as temp:
        zpath = Path(temp) / "GLM-TTS.zip"
        log("[model] 下载 GLM-TTS 推理代码（GitHub zipball，约 60 MB）")
        _download_code_zip(zpath, limiter)
        extract = Path(temp) / "extract"
        with zipfile.ZipFile(zpath) as zf:
            zf.extractall(extract)
        roots = [p for p in extract.iterdir() if p.is_dir()]
        src = roots[0] if len(roots) == 1 else extract
        if not code_files_ok(src):
            raise IOError("推理代码不完整，已保留原目录")
        backup = None
        if os.path.lexists(code):
            backup = home / ("code_glm_old_" + uuid.uuid4().hex)
            code.rename(backup)
            log(f"[model] 已保留旧推理目录：{backup}")
        try:
            src.rename(code)
        except OSError:
            if backup and not os.path.lexists(code):
                backup.rename(code)
            raise
    log(f"[model] 代码就位：{code}")


def ensure_ckpt(code: Path, weights: Path) -> bool:
    """gen_chapter 的载入逻辑按 code/ckpt/… 找模型 → 建 junction/symlink。"""
    link = code / "ckpt"
    if _linked_to(link, weights):
        return True
    if os.path.lexists(link):
        log(f"[model] {link} 已损坏或未指向 {weights}。请先将 ckpt 改名保留，再重试。")
        return False
    if not code.is_dir() or not weights.is_dir():
        return False
    if os.name == "nt":
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(weights)],
                capture_output=True, text=True, errors="replace", timeout=30, creationflags=flags,
            )
            if r.returncode == 0 and _linked_to(link, weights):
                log(f"[model] 已建立 ckpt 目录联接：{link} → {weights}")
                return True
            log(f"  ! mklink /J 失败（{r.stderr.strip() or r.stdout.strip()}）")
        except (OSError, subprocess.SubprocessError) as e:
            log(f"  ! mklink /J 异常：{e}")
    try:
        os.symlink(weights, link, target_is_directory=True)
        log(f"[model] 已建立 ckpt 符号链接：{link} → {weights}")
        return _linked_to(link, weights)
    except OSError as e:
        log(f"  ! 建 {link} 链接失败：{e}")
        log("    不影响权重下载；需要时手动执行："
            f'cmd /c mklink /J "{link}" "{weights}"')
        return False


# ---------------------------------------------------------------- 体检 / 主流程
def do_check(home: Path) -> int:
    weights = home / "weights" / "glm_tts"
    code = home / "code_glm"
    w_ok, c_ok = weights_ready(weights), code_ready(code)
    info = {
        "home": str(home),
        "weights": str(weights),
        "weightsReady": w_ok,
        "weightsBytes": dir_bytes(weights),
        "code": str(code),
        "codeReady": c_ok,
        "ready": w_ok and c_ok,
        "sources": [s["page"] for s in MODEL_SOURCES],
        "codeSources": list(CODE_SOURCES),
    }
    log(json.dumps(info, ensure_ascii=False, indent=1))
    return 0 if info["ready"] else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载 GLM-TTS 权重与推理代码（断点续传 / 限流）")
    ap.add_argument("--home", default="", help="安装目录（默认 config.GLM_HOME）")
    ap.add_argument("--workers", type=int, default=3, help="并发下载线程数（默认 3）")
    ap.add_argument("--max-mbps", type=float, default=80.0,
                    help="合计下载限速 MB/s（0 = 不限；默认 80，别把机器/网络打满）")
    ap.add_argument("--retries", type=int, default=4, help="单文件重试次数（默认 4）")
    ap.add_argument("--check", action="store_true", help="只体检，不下载")
    ap.add_argument("--force-code", action="store_true", help="代码已有也重下")
    args = ap.parse_args(argv)

    home = resolve_home(args.home or None)
    weights = home / "weights" / "glm_tts"
    code = home / "code_glm"
    if args.check:
        return do_check(home)

    def on_sigint(_sig, _frm):  # noqa: ANN001
        _STOP.set()
        log("\n[model] 收到取消信号，正在收尾（.part 保留，下次续传）…")

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, on_sigint)
            except (OSError, ValueError):
                pass

    log("[model] GLM-TTS 配音模型下载")
    log(f"[model] 安装目录：{home}")
    log(f"[model] 权重地址：https://modelscope.cn/models/ZhipuAI/GLM-TTS"
        "（回退 https://huggingface.co/zai-org/GLM-TTS）")
    log(f"[model] 代码地址：https://github.com/zai-org/GLM-TTS")
    home.mkdir(parents=True, exist_ok=True)
    limiter = Limiter(args.max_mbps)

    # 1) 代码（先拿代码，失败也不影响权重；代码很小）
    try:
        install_code(home, limiter, force=args.force_code)
    except KeyboardInterrupt:
        log("[model] 已取消（代码未完成，.part 保留）")
        return 130
    except Exception as e:  # noqa: BLE001
        log(f"[model] !! 推理代码下载失败：{e}")
        log("[model]    权重会继续下；代码可以稍后重试（点「重试」会只补缺的）")

    # 2) 权重
    if weights_ready(weights):
        log(f"[model] 权重已就绪：{weights}（{human(dir_bytes(weights))}）")
        if not code_files_ok(code):
            log("[model] 权重已齐，但推理代码还没就位；再点一次下载会补代码。")
            return 1
        if not ensure_ckpt(code, weights):
            return 1
        emit(done=1, total=1, percent=100.0, speed=0.0, phase="权重已就绪")
        return 0

    files: list[dict] = []
    source = None
    for src in MODEL_SOURCES:
        try:
            files = list_files(src)
            if files:
                source = src
                break
        except Exception as e:  # noqa: BLE001
            log(f"  ! {src['name']} 文件列表失败（{type(e).__name__}: {e}），换源")
    if not files or source is None:
        log("[model] !! 两个模型源的清单都拿不到：检查网络后重试。")
        log("[model]    ModelScope https://modelscope.cn/models/ZhipuAI/GLM-TTS")
        log("[model]    HuggingFace https://huggingface.co/zai-org/GLM-TTS")
        return 1

    total = sum(f["size"] for f in files)
    free = shutil.disk_usage(str(home)).free
    log(f"[model] 源：{source['name']}（{source['page']}）")
    log(f"[model] 权重文件 {len(files)} 个，共 {human(total)} → {weights}")
    if free < total - dir_bytes(weights) + 300 * MB:
        log(f"[model] !! 磁盘空间不足：还需要约 "
            f"{human(total - dir_bytes(weights))}，现在只剩 {human(free)}。")
        return 2

    # 已完成的文件跳过（断点续传 + 单文件校验：大小对得上才算完成）
    todo: list[dict] = []
    for f in files:
        dest = weights / f["path"]
        if dest.is_file() and dest.stat().st_size == f["size"]:
            continue
        if dest.is_file():
            log(f"  ! {f['path']} 大小不符（{dest.stat().st_size}/{f['size']}），重下")
            dest.unlink(missing_ok=True)
        todo.append(f)
    done_before = total - sum(f["size"] for f in todo)
    log(f"[model] 已完成 {human(done_before)}，本次待下 {human(sum(f['size'] for f in todo))}"
        f"（{len(todo)} 个文件，{args.workers} 线程，限速 "
        f"{args.max_mbps:g} MB/s）")

    meter = Meter(weights, files, total)
    meter.phase = "下载权重"
    errors: list[str] = []
    lock = threading.Lock()
    queue = list(todo)
    qlock = threading.Lock()

    def worker() -> None:
        while not _STOP.is_set():
            with qlock:
                if not queue:
                    return
                f = queue.pop(0)
            dest = weights / f["path"]
            meter.current = f"{f['path']}（{human(f['size'])}）"
            try:
                download_one(f["path"], dest, f["size"], MODEL_SOURCES,
                             limiter, retries=args.retries)
                meter.current = f["path"]
            except KeyboardInterrupt:
                return
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"{f['path']}: {e}")
                log(f"  ✗ {f['path']} 失败：{e}")

    with Reporter(meter):
        threads = [threading.Thread(target=worker, name=f"ts-model-{i}", daemon=True)
                   for i in range(max(1, args.workers))]
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(timeout=0.5)
                if _STOP.is_set():
                    break
    if _STOP.is_set():
        log("[model] 已取消：.part 都保留着，重新点下载会从断点续传。")
        return 130

    # 逐文件复核
    missing = [f["path"] for f in files
               if not (weights / f["path"]).is_file()
               or (weights / f["path"]).stat().st_size != f["size"]]
    if errors or missing:
        log(f"[model] !! 有 {len(missing or errors)} 个文件没下完：")
        for line in (errors or missing)[:8]:
            log("     " + str(line))
        log("[model]    重新运行本命令会只补缺的文件（已下的不会重下）。")
        return 1
    if not weights_ready(weights):
        log("[model] 权重缺失或文件长度异常，请检查下载源后重试。")
        return 1
    if not code_files_ok(code):
        log("[model] 权重已齐，但推理代码还没就位；再点一次下载会补代码。")
        return 1
    if not ensure_ckpt(code, weights):
        return 1
    meter.finish()
    log("[model] 全部完成：权重 + 代码 + ckpt 链接。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
