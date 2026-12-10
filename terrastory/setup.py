"""首启准备（setup）：状态探测 + 后台下载 / 建索引任务。

为什么要这一层
--------------
旧版把「素材没下」交给便携包的 Win32 对话框 + 独立控制台，和应用的界面是两套
东西；模型则根本没有下载入口。现在 Electron 启动后先问这里：

    GET  /api/setup/status              → 每块就绪没有、占多大、磁盘还剩多少
    POST /api/setup/start               → 起一个后台任务（assets / model / indexes / all）
    GET  /api/setup/job/{id}            → 任务进度（百分比 / 速度 / 当前步骤 / 日志尾巴）
    POST /api/setup/job/{id}/cancel     → 杀整棵子进程树

设计要点
--------
1. **只认盘上产物**：ready 的判断全部看文件在不在（不看 data/_bootstrap.json），
   因为用户可能手动拷过 data/，也可能只下了一半。
2. **复用现成编排**：素材 / 索引直接用 ``pipeline/bootstrap.py`` 子进程跑
   （它自己就支持断点续传 / 限流 / 重试），这里只负责解析输出、算百分比；
   模型用 ``pipeline/fetch_model.py``（ModelScope 优先，失败回退 HuggingFace 镜像）。
3. **一个任务一个线程**：同一时间只允许一个 setup 任务，避免两套 bootstrap
   同时写 data/ 打架。重复 start 直接复用正在跑的任务。
4. **取消 = 杀树**：Windows 用 taskkill /T /F，POSIX 用进程组，避免留下孤儿下载进程。
5. **进度两条来源**：素材 / 索引看盘上字节增长（bootstrap 的每步输出用来给
   阶段文案），模型看 fetch_model.py 的 ``PROGRESS {json}`` 结构化行。
6. **失败说人话**：网络 / 磁盘 / 缺依赖各给一条可直接照做的提示，不甩 traceback。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import config

GB = 1024 ** 3
MB = 1024 ** 2

# 体积口径与 pipeline/bootstrap.py 的 SIZE_HINT 对齐
# （library + story + assets + voices + sim）。实测全量约 7.8 GB：
#   library 1.11 + assets 6.53 + story 0.06 + voices 0.11 + sim 0.004
# 旧口径 11 GB 把开发机 data/voices/.cache 里的 faster-whisper 模型（2.9 GB）
# 也算成「用户的参考音色」，于是首启进度永远停在 70% 左右。
EST_ASSETS = 8.2 * GB
EST_MODEL = int(8.3 * GB)          # GLM-TTS 权重约 8.3 GB（+ 代码几十 MB）
EST_INDEXES = 30 * MB

ROOT = config.ROOT
BOOTSTRAP = ROOT / "pipeline" / "bootstrap.py"
FETCH_MODEL = ROOT / "pipeline" / "fetch_model.py"

# 步骤定义：顺序 = 「全部开始」的执行顺序
STEP_KEYS = ("assets", "indexes", "model")
STEP_TITLES = {
    "assets": "剧情与美术素材",
    "indexes": "索引",
    "model": "配音模型",
}

_NET_PAT = re.compile(
    r"(ConnectionError|ConnectionResetError|Max retries|RemoteDisconnected|"
    r"Temporary failure in name resolution|getaddrinfo|SSLError|SSL:|"
    r"timed out|TimeoutError|HTTP Error (?:429|5\d\d)|EOF occurred|"
    r"IncompleteRead|URLError|ProxyError|ECONNRESET|ETIMEDOUT|"
    r"urlopen error|Connection aborted|网络)",
    re.I,
)
_DISK_PAT = re.compile(r"(No space left|磁盘|Errno 28|ENOSPC|空间不足)", re.I)
_MISSING_DEP_PAT = re.compile(
    r"(ModuleNotFoundError|ImportError|No module named|DLL load failed)", re.I
)

# ---------------------------------------------------------------- 小工具
def human(n: float) -> str:
    n = float(max(0.0, n or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0
    return "0 B"


def dir_bytes(path: Path, skip_top: tuple[str, ...] = ()) -> int:
    """递归量体积；``skip_top`` 里的顶层子目录不计（如 code_glm/ckpt junction）。"""
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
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


def count_files(path: Path, pattern: str) -> int:
    try:
        return sum(1 for _ in path.glob(pattern))
    except OSError:
        return 0


def disk_free(path: Path) -> int:
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return -1


# ---------------------------------------------------------------- 路径 / 就绪判断
def assets_bytes() -> int:
    """和 bootstrap 的口径一致：library + story + assets + voices + sim。

    ``data/voices/.cache`` 不算：里面是 charword_table / faster-whisper 之类
    的中间物（开发机上能到 2.9 GB），不是用户下载的参考音色。
    """
    return (
        dir_bytes(config.LIBRARY)
        + dir_bytes(config.DATA / "story")
        + dir_bytes(config.DATA / "assets")
        + dir_bytes(config.VOICES, skip_top=(".cache",))
        + dir_bytes(config.DATA / "sim")
    )


def assets_ready() -> bool:
    """剧情库 + 立绘/背景/音频 + 参考音色，且总体积到量。

    只卡关键产物 + 体积下限（约 6.6 GB），不要求每个文件都在 —— 否则用户
    手动补过一部分 data/ 也会被判「没准备好」。真正的完整性由 bootstrap 的
    幂等抓取负责（点「继续下载」会补齐）。
    """
    catalog = config.LIBRARY / "catalog.json"
    if not catalog.is_file() or catalog.stat().st_size < 1024:
        return False
    if count_files(config.SCENE, "*.json") < 1:
        return False
    if count_files(config.VOICES, "*.wav") < 10:
        return False
    # 旁白 / NPC 池的固定音色（首启从公共仓 seed 下载）。缺了配音会退到
    # 「随便一个干员音色」的兜底，旁白和 NPC 的听感都不对。
    for vid in ("_npc", "end_admin_f", "end_admin_m"):
        if not (config.VOICES / f"{vid}.wav").is_file():
            return False
        if not (config.VOICES / f"{vid}.txt").is_file():
            return False
    if count_files(config.DATA / "assets" / "characters", "*") < 1:
        return False
    if count_files(config.DATA / "assets" / "background", "*") < 1:
        return False
    # 演出剧本（data/story）是「演出回放」的必需品：章节正文和演出脚本是两套
    # 数据，缺了就会点演出直接 text 404。按「本地章节数」的 90% 卡下限 ——
    # 上游个别章节确实没有剧本（实测 6 份），不能要求 1:1。
    scenes = count_files(config.SCENE, "*.json")
    if scenes:
        story = (sum(1 for _ in (config.DATA / "story").rglob("*.txt"))
                 if (config.DATA / "story").is_dir() else 0)
        if story < scenes * 0.9:
            return False
    return assets_bytes() >= int(EST_ASSETS * 0.6)


def indexes_bytes() -> int:
    total = 0
    for name in ("search_index.json.gz", "search_index.meta.json",
                 "pinyin_index.json.gz", "pinyin_index.meta.json"):
        total += dir_bytes(config.DATA / name)
    total += dir_bytes(config.DATA / "thumbs")
    return total


def indexes_ready() -> bool:
    """搜索 / 拼音索引就绪即可阅读 + 搜索。缩略图不算硬门槛（缺了只是浮层没图）。"""
    return (
        (config.DATA / "search_index.json.gz").is_file()
        and (config.DATA / "pinyin_index.json.gz").is_file()
    )


def model_paths() -> tuple[Path, Path, Path]:
    """(home, weights, code)。复用 config 的 GLM_HOME/GLM_CODE/GLM_WEIGHTS 逻辑。

    - 打包版：build_pack 把 config.COMMUTING 改写成 ``<包根>/_extra``，
      于是 config.GLM_HOME == ``<包根>/_extra/glm`` —— 正是下载目标。
    - 源码版：config.GLM_HOME 指向开发机的 overnight_tts（本机已有模型，
      不该再下第二份 8.3 GB）；若该目录不存在（全新机器），退回
      ``config.COMMUTING/glm``，与打包版同构。
    - ``TERRASTORY_GLM_HOME`` 可覆盖（测试 / 自定义安装位置用）。
    """
    env = os.environ.get("TERRASTORY_GLM_HOME")
    if env:
        home = Path(env)
    else:
        home = config.GLM_HOME
        if not home.exists():
            home = config.COMMUTING / "glm"
    return home, home / "weights" / "glm_tts", home / "code_glm"


# GLM-TTS 权重仓库（ModelScope 国内优先 / HuggingFace 及镜像回退）。
# 两个源的文件树是一样的：llm/ flow/ speech_tokenizer/ vocos2d/ hift/ vq32k-phoneme-tokenizer/
MODEL_SOURCES = (
    {
        "name": "ModelScope",
        "kind": "modelscope",
        "repo": "ZhipuAI/GLM-TTS",
        "filesApi": "https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo/files?Revision=master&Recursive=true",
        "fileUrl": "https://modelscope.cn/api/v1/models/ZhipuAI/GLM-TTS/repo?Revision=master&FilePath={path}",
        "homepage": "https://modelscope.cn/models/ZhipuAI/GLM-TTS",
    },
    {
        "name": "HuggingFace",
        "kind": "huggingface",
        "repo": "zai-org/GLM-TTS",
        "filesApi": "https://huggingface.co/api/models/zai-org/GLM-TTS/tree/main?recursive=true",
        "fileUrl": "https://huggingface.co/zai-org/GLM-TTS/resolve/main/{path}",
        "homepage": "https://huggingface.co/zai-org/GLM-TTS",
    },
    {
        "name": "HuggingFace 镜像",
        "kind": "huggingface",
        "repo": "zai-org/GLM-TTS",
        "filesApi": "https://hf-mirror.com/api/models/zai-org/GLM-TTS/tree/main?recursive=true",
        "fileUrl": "https://hf-mirror.com/zai-org/GLM-TTS/resolve/main/{path}",
        "homepage": "https://hf-mirror.com/zai-org/GLM-TTS",
    },
)

# 权重就绪判据：关键文件在 + 总体积 ≥ 7.5 GiB（远端约 8.28 GiB；留一点余量，
# 允许上游重新上传 / 量化版本替换）。
WEIGHT_KEYS = (
    "flow/flow.pt",
    "flow/config.yaml",
    "llm/model.safetensors.index.json",
    "llm/model-00001-of-00002.safetensors",
    "llm/model-00002-of-00002.safetensors",
    "speech_tokenizer/model.safetensors",
    "vocos2d/generator_jit.ckpt",
    "vq32k-phoneme-tokenizer/tokenizer.model",
)


def weights_ready(weights: Path) -> bool:
    if not weights.is_dir():
        return False
    for rel in WEIGHT_KEYS:
        p = weights / rel
        if not p.is_file() or p.stat().st_size <= 0:
            return False
    return dir_bytes(weights) >= int(7.5 * GB)


def code_ready(code: Path) -> bool:
    return (
        (code / "glmtts_inference.py").is_file()
        and (code / "utils").is_dir()
        and (code / "ckpt").exists()
    )


def model_bytes() -> int:
    _home, weights, code = model_paths()
    # code_glm/ckpt 是指向 weights 的 junction，不能重复累计
    return dir_bytes(weights) + dir_bytes(code, skip_top=("ckpt",))


def model_ready() -> bool:
    _home, weights, code = model_paths()
    return weights_ready(weights) and code_ready(code)


# ---------------------------------------------------------------- 状态（带缓存）
_STATUS_TTL = 4.0
_status_cache: dict = {"at": 0.0, "data": None}
_status_lock = threading.Lock()


def invalidate_status() -> None:
    _status_cache["at"] = 0.0
    _status_cache["data"] = None


def _item(key: str, title: str, ready: bool, nbytes: int, est: int,
          optional: bool = False, note: str = "") -> dict:
    out = {
        "key": key,
        "title": title,
        "ready": bool(ready),
        "bytes": int(nbytes),
        "estBytes": int(est),
        "optional": bool(optional),
    }
    if note:
        out["note"] = note
    return out


def _build(light: bool = False) -> dict:
    a_ready, i_ready, m_ready = assets_ready(), indexes_ready(), model_ready()
    items = [
        _item("assets", "剧情与美术素材", a_ready, 0 if light else assets_bytes(), EST_ASSETS),
        _item("indexes", "索引", i_ready, 0 if light else indexes_bytes(), EST_INDEXES),
        _item("model", "配音模型", m_ready, 0 if light else model_bytes(), EST_MODEL,
              note="用于「生成」页；没有它时阅读 / 演出照常，但生成配音不可用"),
    ]
    return {
        "ready": bool(a_ready and i_ready and m_ready),
        "items": items,
        "disk": {
            "free": disk_free(config.ROOT),
            "total": _disk_total(),
        },
        "coreRequired": ["assets", "indexes"],
        "required": ["assets", "indexes", "model"],
        "running": None,
    }


def status(light: bool = False) -> dict:
    """GET /api/setup/status 的返回体。

    - ``light=True``：只判 ready、不量体积（Electron 启动时决定加载哪一页用，
      几百毫秒内返回；不进缓存，避免把 bytes=0 的版本缓存给准备页）。
    - 默认：带各块体积，4 秒缓存，避免 800ms 轮询反复扫 2.6 万个文件。
    """
    if light:
        out = _build(light=True)
        out["running"] = _running_summary()
        return out
    now = time.time()
    with _status_lock:
        cached = _status_cache["data"]
        if cached is not None and now - _status_cache["at"] < _STATUS_TTL:
            out = dict(cached)
            out["running"] = _running_summary()
            return out

    data = _build(light=False)
    with _status_lock:
        _status_cache["at"] = now
        _status_cache["data"] = data
    out = dict(data)
    out["running"] = _running_summary()
    return out


def _disk_total() -> int:
    try:
        return shutil.disk_usage(str(config.ROOT)).total
    except OSError:
        return 0


# ---------------------------------------------------------------- 任务
class _Cancelled(Exception):
    pass


class _StepFailed(Exception):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def _overall_percent(job: Job, key: str, item_percent: float) -> float:
    """总进度 = 已完成的整块 + 当前块内部进度，按块数平均。"""
    keys = list(job.items)
    if key not in keys:
        return float(item_percent)
    done = sum(1 for k in keys[:keys.index(key)] if job.items[k]["status"] == "done")
    inner = max(0.0, min(100.0, float(item_percent or 0.0)))
    return round((done + inner / 100.0) * 100.0 / max(1, len(keys)), 1)


class Job:
    def __init__(self, what: str, force: bool = False) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.what = what
        self.force = bool(force)
        self.status = "queued"      # queued | running | done | failed | cancelled | partial
        self.phase = "排队中"
        self.percent = 0.0
        self.done = 0
        self.total = 0
        self.speed = 0.0
        self.error: str | None = None
        self.hint: str | None = None
        self.startedAt = time.time()
        self.finishedAt: float | None = None
        self.log: list[str] = []
        self.cancelled = False
        self.proc: subprocess.Popen | None = None
        self.items: dict[str, dict] = {}
        for key in _steps_for(what):
            self.items[key] = {
                "key": key,
                "title": STEP_TITLES[key],
                "status": "pending",     # pending | running | done | failed | cancelled
                "phase": "",
                "percent": 0.0,
                "done": 0,
                "total": 0,
                "speed": 0.0,
            }
        self._lock = threading.RLock()
        self._last_bytes = 0
        self._last_at = time.time()

    # ---- 输出 / 进度 ----
    def add_log(self, line: str) -> None:
        line = str(line or "").rstrip()
        if not line:
            return
        with self._lock:
            self.log.append(line)
            if len(self.log) > 600:
                self.log = self.log[-600:]

    def set_item(self, key: str, **kw) -> None:
        with self._lock:
            self.items[key].update(kw)

    def set_step_progress(self, key: str, done: int, total: int,
                          percent: float, speed: float | None = None) -> None:
        with self._lock:
            item = self.items[key]
            item["done"] = int(done)
            item["total"] = int(total)
            item["percent"] = round(max(0.0, min(99.0 if item["status"] == "running" else 100.0,
                                               float(percent))), 1)
            if speed is not None:
                item["speed"] = float(speed)
                self.speed = float(speed)
            if item["status"] == "running":
                self.phase = item.get("phase") or self.phase
            self.done, self.total = int(done), int(total)
            self.percent = _overall_percent(self, key, item["percent"])

    def sample_bytes(self, key: str, nbytes: int, total: int,
                     calc_speed: bool = True) -> None:
        """按盘上字节更新进度 + 速度（EMA 平滑）。"""
        now = time.time()
        with self._lock:
            prev_b, prev_t = self._last_bytes, self._last_at
            speed = self.speed
            if calc_speed and nbytes >= prev_b and now > prev_t:
                inst = (nbytes - prev_b) / (now - prev_t)
                speed = inst if speed <= 0 else speed * 0.65 + inst * 0.35
            self._last_bytes, self._last_at = nbytes, now
            pct = min(99.0, nbytes * 100.0 / total) if total else 0.0
            self.set_step_progress(key, nbytes, total, pct, speed if calc_speed else 0.0)

    def snapshot(self, tail: int = 80) -> dict:
        with self._lock:
            out = {
                "id": self.id,
                "what": self.what,
                "force": self.force,
                "status": self.status,
                "phase": self.phase,
                "percent": round(self.percent, 1),
                "done": self.done,
                "total": self.total,
                "speed": round(self.speed, 1),
                "error": self.error,
                "hint": self.hint,
                "startedAt": self.startedAt,
                "finishedAt": self.finishedAt,
                "items": {k: dict(v) for k, v in self.items.items()},
            }
            out["logTail"] = self.log[-max(1, min(tail, 400)):]
            return out


JOBS: dict[str, Job] = {}
_JOBS_LOCK = threading.Lock()
_ACTIVE: Job | None = None


def _steps_for(what: str) -> list[str]:
    if what == "all":
        return ["assets", "indexes", "model"]
    if what in STEP_KEYS:
        return [what]
    raise ValueError(f"不认识的 setup 项：{what}")


def _running_summary() -> dict | None:
    with _JOBS_LOCK:
        job = _ACTIVE
        if job is None or job.status not in ("queued", "running"):
            return None
        return {
            "id": job.id,
            "what": job.what,
            "status": job.status,
            "phase": job.phase,
            "percent": round(job.percent, 1),
        }


def start(what: str, force: bool = False) -> dict:
    """起后台任务；已有任务在跑就复用（返回 reused=true）。

    ``force=True`` 只影响素材 / 索引：给 pipeline/bootstrap.py 加 ``--force``，
    让 fetch_* 重新检查一遍（旧文件不会重下，缺的 / 坏的才补）。用于
    「剧情更新了」和「素材被误删 / 损坏」两种情况。
    """
    global _ACTIVE
    what = (what or "").strip().lower()
    _steps_for(what)                              # 校验
    with _JOBS_LOCK:
        job = _ACTIVE
        if job is not None and job.status in ("queued", "running"):
            return {"jobId": job.id, "status": job.status, "what": job.what, "reused": True}
        job = Job(what, force=force)
        JOBS[job.id] = job
        # 只保留最近 20 个
        for jid in list(JOBS)[:-20]:
            JOBS.pop(jid, None)
        _ACTIVE = job
    threading.Thread(target=_run, args=(job,), name=f"ts-setup-{job.id}", daemon=True).start()
    return {"jobId": job.id, "status": job.status, "what": job.what, "reused": False}


def get_job(job_id: str, tail: int = 80) -> dict | None:
    job = JOBS.get(job_id)
    return job.snapshot(tail) if job else None


def cancel(job_id: str) -> dict | None:
    job = JOBS.get(job_id)
    if job is None:
        return None
    if job.status not in ("queued", "running"):
        return {"jobId": job_id, "status": job.status, "cancelRequested": False}
    job.cancelled = True
    job.phase = "正在取消…"
    _kill_proc(job.proc)
    return {"jobId": job_id, "status": job.status, "cancelRequested": True}


# ---------------------------------------------------------------- 进程树
def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    pid = proc.pid
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            import signal as _signal
            try:
                os.killpg(os.getpgid(pid), _signal.SIGTERM)
            except OSError:
                proc.terminate()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _popen(cmd: list[str]) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    kwargs: dict = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        **kwargs,
    )


# ---------------------------------------------------------------- 执行：bootstrap
_BOOTSTRAP_HEADER = re.compile(r"〔(\d+)/(\d+)〕\s*(.+?)\s*\[([a-z_]+)\]\s*$")


def _run_bootstrap(job: Job, key: str) -> None:
    """跑 pipeline/bootstrap.py（素材 / 索引），按盘上字节或步骤数算进度。"""
    item = job.items[key]
    if key == "assets":
        only = "library,story,assets,voices,simdata"
        total = EST_ASSETS
    else:
        # 有立绘才带 thumbs（否则 build_thumbs 会因为缺 characters 失败）
        only = "indexes,thumbs" if assets_ready() else "indexes"
        total = max(1, len(only.split(",")))

    job.set_item(key, status="running", phase="启动下载…", total=total)
    job.phase = "启动下载…"
    job.add_log(f"$ python -m pipeline.bootstrap --only {only}")

    cmd = [
        sys.executable, "-u", str(BOOTSTRAP),
        "--only", only, "--workers", "8", "--interval", "0.12", "--retries", "2",
    ]
    if job.force and key == "assets":
        # 让 bootstrap 重新检查每一步；fetch_* 自己幂等，已存在的文件不会重下，
        # 只有新章节 / 缺失 / 损坏的文件才补。剧情更新的入口就是这个。
        cmd += ["--force", "library,story,assets,voices,simdata"]
    elif job.force and key == "indexes":
        # 素材更新后索引必须重建，否则搜索 / 缩略图还是旧的
        cmd += ["--force", "search_index,pinyin_index,thumbs"]
    proc = _popen(cmd)
    job.proc = proc
    step_info = {"index": 0, "count": max(1, len(only.split(","))), "name": ""}
    stop = threading.Event()

    def reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            job.add_log("  " + line if not line.startswith("=") else line)
            m = _BOOTSTRAP_HEADER.search(line)
            if m:
                step_info["index"] = int(m.group(1))
                step_info["count"] = max(1, int(m.group(2)))
                step_info["name"] = m.group(4)
                title = m.group(3).strip()
                job.set_item(key, phase=title)
                job.phase = title
                if key == "indexes":
                    done = max(0, step_info["index"] - 1)
                    pct = done * 100.0 / step_info["count"]
                    job.set_step_progress(key, done, step_info["count"], pct)
            elif line.strip().startswith("$ "):
                # 只留脚本名 + 参数：别把解释器的绝对路径甩到界面「当前步骤」里
                parts = line.strip()[2:].split()
                if len(parts) >= 2 and parts[0].lower().endswith(("python.exe", "python")):
                    parts = [Path(parts[1]).name] + parts[2:]
                job.set_item(key, phase=" ".join(parts)[:100])

    def monitor() -> None:
        while not stop.wait(2.0):
            try:
                if key == "assets":
                    job.sample_bytes(key, assets_bytes(), total)
                else:
                    n = step_info["count"]
                    idx = max(1, step_info["index"])
                    done = max(0, idx - 1)
                    job.set_step_progress(key, done, n, done * 100.0 / n, 0.0)
            except OSError:
                pass

    rt = threading.Thread(target=reader, name=f"ts-setup-{key}-out", daemon=True)
    mt = threading.Thread(target=monitor, name=f"ts-setup-{key}-mon", daemon=True)
    rt.start()
    mt.start()
    try:
        code = proc.wait()
    finally:
        stop.set()
        rt.join(timeout=5)
        mt.join(timeout=5)
        job.proc = None

    if job.cancelled:
        raise _Cancelled()
    if code != 0:
        raise _StepFailed(
            f"pipeline/bootstrap.py 退出码 {code}",
            _humanize(job, key),
        )
    # 收尾：按真实产物把百分比钉到 100（bootstrap 退出 0 = 全部步骤完成）
    job.set_item(key, status="done", percent=100.0, phase="完成", speed=0.0)
    if key == "assets":
        b = assets_bytes()
        job.set_item(key, done=b, total=max(b, EST_ASSETS))
        job.done, job.total = b, max(b, EST_ASSETS)
    else:
        job.done, job.total = step_info["count"], step_info["count"]
    with job._lock:
        job.percent = _overall_percent(job, key, 100.0)


# ---------------------------------------------------------------- 执行：模型
def _run_model(job: Job) -> None:
    item = job.items["model"]
    home, _weights, _code = model_paths()
    job.set_item("model", status="running", phase="连接模型源…", total=EST_MODEL)
    job.phase = "连接模型源…"
    job.add_log(f"$ python pipeline/fetch_model.py --home {home}")

    cmd = [
        sys.executable, "-u", str(FETCH_MODEL),
        "--home", str(home),
        "--workers", "3",
        "--max-mbps", "80",
    ]
    proc = _popen(cmd)
    job.proc = proc
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("PROGRESS "):
                try:
                    d = json.loads(line[len("PROGRESS "):])
                except ValueError:
                    continue
                pct = max(0.0, min(100.0, float(d.get("percent") or 0.0)))
                job.set_item(
                    "model",
                    done=int(d.get("done") or 0),
                    total=int(d.get("total") or EST_MODEL),
                    phase=str(d.get("phase") or item["phase"] or "下载中"),
                )
                job.set_step_progress(
                    "model",
                    int(d.get("done") or 0),
                    int(d.get("total") or EST_MODEL),
                    pct,
                    float(d.get("speed") or 0.0),
                )
                job.phase = job.items["model"]["phase"]
                continue
            job.add_log(line)
            if line.startswith("[model]"):
                job.set_item("model", phase=line[7:].strip()[:110])
                job.phase = line[7:].strip()[:110]
        code = proc.wait()
    finally:
        job.proc = None

    if job.cancelled:
        raise _Cancelled()
    if code != 0:
        raise _StepFailed(f"pipeline/fetch_model.py 退出码 {code}", _humanize(job, "model"))
    job.set_item("model", status="done", percent=100.0, phase="完成", speed=0.0)
    with job._lock:
        job.percent = _overall_percent(job, "model", 100.0)
        job.total = max(job.total, EST_MODEL)
        job.done = job.total


# ---------------------------------------------------------------- 人话错误
def _humanize(job: Job, key: str) -> str:
    text = "\n".join(job.log[-60:])
    free = disk_free(ROOT)
    # 工程性错误（不是网络/磁盘）：别让用户以为「再点一次就会好」。
    if re.search(r"FileNotFoundError|No such file or directory|Errno 2", text):
        return ("素材/索引步骤写文件失败（目录不存在或没有写权限）。"
                "这是程序错误，不是网络问题；请把 logs 里的最后几行发出来。"
                "点「重试」会从断点继续。")
    if _DISK_PAT.search(text):
        return (
            "磁盘空间不足：" + (f"现在只剩 {human(free)}。" if free >= 0 else "")
            + "清理磁盘后点「重试」，已下载的不会丢。"
        )
    if _MISSING_DEP_PAT.search(text):
        return (
            "缺少 Python 依赖：多半是分片压缩包（part1 / part2）没有全部解压到同一个"
            "目录。请按 README.txt 的说明重新解压，再点「重试」。"
        )
    if _NET_PAT.search(text):
        return "网络连接失败：检查网络后点「重试」，已下载的不会丢。"
    return "下载中断了：点「重试」会从断点继续，已下载的不会丢。"


# ---------------------------------------------------------------- 主流程
def _run(job: Job) -> None:
    job.status = "running"
    for key in list(job.items):
        if job.cancelled:
            break
        try:
            if key == "assets":
                _run_bootstrap(job, "assets")
            elif key == "indexes":
                _run_bootstrap(job, "indexes")
            elif key == "model":
                _run_model(job)
        except _Cancelled:
            job.status = "cancelled"
            job.set_item(key, status="cancelled", phase="已取消")
            job.phase = "已取消"
            job.speed = 0.0
            break
        except _StepFailed as e:
            job.set_item(key, status="failed", phase="失败", speed=0.0)
            job.phase = "失败"
            job.error = str(e)
            job.hint = e.hint or _humanize(job, key)
            # 「全部开始」时素材/索引成功、模型失败 → 只算部分完成：素材已经能用，
            # 但配音模型没到位（准备页会把它标红，不假装全部完成）
            done_required = all(
                job.items[k]["status"] == "done" for k in ("assets", "indexes")
                if k in job.items
            )
            if job.what == "all" and key == "model" and done_required:
                job.status = "partial"
            else:
                job.status = "failed"
            break
        except Exception as e:  # noqa: BLE001 —— 兜底：任何异常都翻成人话
            import traceback
            job.add_log(traceback.format_exc())
            job.set_item(key, status="failed", phase="失败", speed=0.0)
            job.phase = "失败"
            job.error = f"{type(e).__name__}: {e}"
            job.hint = _humanize(job, key)
            job.status = "failed"
            break
    else:
        job.status = "done"
        job.percent = 100.0
        job.phase = "准备完成"

    # 取消可能落在两步之间（此时没有子进程可杀，也不会抛 _Cancelled）
    if job.cancelled and job.status == "running":
        job.status = "cancelled"
        job.phase = "已取消"
        for it in job.items.values():
            if it["status"] == "running":
                it["status"] = "cancelled"
                it["phase"] = "已取消"
    # 没轮到的步骤标成跳过
    for k, it in job.items.items():
        if it["status"] == "pending":
            it["status"] = "skipped"
    if job.finishedAt is None:
        job.finishedAt = time.time()
    job.speed = 0.0
    invalidate_status()


def reset_for_tests() -> None:
    """测试用：清掉内存里的任务状态。"""
    global _ACTIVE
    with _JOBS_LOCK:
        JOBS.clear()
        _ACTIVE = None
    invalidate_status()
