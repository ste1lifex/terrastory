"""首启准备（setup）：状态探测 + 后台下载 / 建索引任务。

为什么要这一层
--------------
旧版把「素材没下」交给便携包的 Win32 对话框 + 独立控制台，和应用的界面是两套
东西；模型则根本没有下载入口。现在 Electron 启动后先问这里：

    GET  /api/setup/status              → 每块就绪没有、占多大、磁盘还剩多少
    POST /api/setup/start               → 阅读、演出、配音或单独下载 runtime / model / voices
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

from . import config, engines, runtime_install, catalog_updates

GB = 1024 ** 3
MB = 1024 ** 2

# 体积口径与 pipeline/bootstrap.py 的 SIZE_HINT 对齐
# （library + story + assets + voices + sim）。实测全量约 7.8 GB：
#   library 1.11 + assets 6.53 + story 0.06 + voices 0.11 + sim 0.004
# 旧口径 11 GB 把开发机 data/voices/.cache 里的 faster-whisper 模型（2.9 GB）
# 也算成「用户的参考音色」，于是首启进度永远停在 70% 左右。
EST_READING = 440 * MB  # 正文约 418 MB，另有目录和下载记录
EST_ASSETS = int(8.25 * GB)
EST_VOICES = int(0.20 * GB)
EST_INDEXES = 30 * MB

ROOT = config.ROOT
BOOTSTRAP = ROOT / "pipeline" / "bootstrap.py"

# 步骤定义：顺序 = 「全部开始」的执行顺序
DUB_KEYS = ("runtime", "model", "voices")
STEP_KEYS = ("assets", "indexes", *DUB_KEYS)
STEP_TITLES = {
    "catalog": "剧情目录", "chapter": "本章正文", "book": "整部正文", "stage": "本章演出",
    "reading": "剧情正文",
    "assets": "剧情与美术素材",
    "indexes": "索引",
    "runtime": "配音运行环境", "voices": "参考音色", "dub": "本地配音",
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
_DISK_PAT = re.compile(r"(No space left|磁盘(?:空间不够|快满|已满)|Errno 28|ENOSPC|空间不足)", re.I)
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
    """演出与正文资源，不含可选配音组件。"""
    return (
        dir_bytes(config.LIBRARY)
        + dir_bytes(config.DATA / "story")
        + dir_bytes(config.DATA / "assets")
        + dir_bytes(config.DATA / "sim")
    )


def reading_info() -> dict:
    """按目录逐一核对正文。下载中途只有分片、无已发布目录时不能进入。"""
    from . import library
    files = library.scene_sizes()
    catalog = config.LIBRARY / "catalog.json"
    try:
        ids = [row["id"] for row in library.catalog_rows()]
    except (OSError, ValueError, RecursionError):
        ids = []
    count = sum(bool(files.get(sid)) for sid in ids)
    return {"key": "reading", "title": STEP_TITLES["reading"], "count": count,
            "total": len(ids), "ready": bool(ids and count == len(ids)),
            "bytes": sum(files.values()) + dir_bytes(catalog), "estBytes": EST_READING}


def assets_ready(*, measured: int | None = None, light: bool = False, allow_pending: bool = False) -> bool:
    """剧情库 + 立绘/背景/音频，且总体积到量。

    只卡关键产物 + 体积下限（约 5 GB），不要求每个文件都在 —— 否则用户
    手动补过一部分 data/ 也会被判「没准备好」。真正的完整性由 bootstrap 的
    幂等抓取负责（点「继续下载」会补齐）。
    """
    catalog = config.LIBRARY / "catalog.json"
    if not catalog.is_file() or catalog.stat().st_size < 1024:
        return False
    if count_files(config.SCENE, "*.json") < 1:
        return False
    if count_files(config.DATA / "assets" / "characters", "*") < 1:
        return False
    if count_files(config.DATA / "assets" / "background", "*") < 1:
        return False
    # 演出剧本（data/story）是「演出回放」的必需品：章节正文和演出脚本是两套
    # 数据，缺了就会点演出直接 text 404。按「本地章节数」的 90% 卡下限 ——
    # 上游个别章节确实没有剧本（实测 6 份），不能要求 1:1。
    # 档案、模组和 is_* 静态记录没有独立的模拟器剧本。
    scenes = count_files(config.SCENE, "ak_*.json")
    if scenes:
        story = (sum(1 for _ in (config.DATA / "story").rglob("*.txt"))
                 if (config.DATA / "story").is_dir() else 0)
        if story < scenes * 0.9:
            return False
        from . import library
        if library.has_unfinished_media(allow_pending=allow_pending):
            return False
    # 启动时只核对关键目录，详细体积留给准备页，避免逐个 stat 数万份素材。
    return light or (assets_bytes() if measured is None else measured) >= int(EST_ASSETS * 0.6)


def portrait_coverage(scene_id: str = "") -> dict:
    """按当前文件核对，不接受旧版覆盖率里的“只下了底图”作为完整演出。"""
    from pipeline import fetch_assets, fetch_story_text

    if scene_id and not re.fullmatch(r"ak_[A-Za-z0-9_-]+", scene_id):
        raise ValueError("请选择有演出的章节")
    try:
        catalog = config.DATA / "assets/character.json"
        if any(p.is_symlink() or p.is_junction() for p in (catalog, catalog.parent)):
            raise ValueError
        if not catalog or not 0 < catalog.stat().st_size <= 16 * MB:
            raise ValueError
        meta = json.loads(catalog.read_bytes())
        if not isinstance(meta, dict) or not meta:
            raise ValueError
        if scene_id:
            asset = fetch_assets.scene_asset(scene_id)
            if not asset or not fetch_story_text.script_asset(asset):
                raise ValueError
            # 只核对立绘，不触发声音变量、CDN 索引或其它网络请求。
            script = (config.DATA / "story" / f"{asset}.txt").read_text(encoding="utf-8")
            refs = fetch_assets.Refs(character=fetch_assets.parse_script(script).character)
            resolver = fetch_assets.Resolver(meta, fetch_assets.Indexes(None))
            needs = fetch_assets.build_needs(refs, resolver)
        else:
            needs = fetch_assets.all_characters(meta, with_expressions=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("请先补齐本章演出和角色资料" if scene_id else "请先下载或修复演出素材中的角色资料") from None

    return fetch_assets.portrait_stats(needs, assets=config.DATA / "assets")


def voices_ready() -> bool:
    return (count_files(config.VOICES, "*.wav") >= 10
            and (config.VOICES / "name_map.json").is_file()
            and all((config.VOICES / (vid + ext)).is_file()
                    for vid in ("_npc", "end_admin_f", "end_admin_m") for ext in (".wav", ".txt")))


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


def model_bytes() -> int:
    return engines.ACTIVE.model.size()


def model_ready() -> bool:
    return engines.ACTIVE.model.ready()


# ---------------------------------------------------------------- 状态（带缓存）
_STATUS_TTL = 4.0
_status_cache: dict = {"at": 0.0, "data": None, "generation": 0}
_status_lock = threading.Lock()


def invalidate_status() -> None:
    with _status_lock:
        _status_cache.update(at=0.0, data=None, generation=_status_cache["generation"] + 1)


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
    reading = reading_info()
    size = 0 if light else assets_bytes()
    a_ready = reading["ready"] and assets_ready(measured=size, light=light)
    i_ready, m_ready = indexes_ready(), model_ready()
    engine = engines.ACTIVE
    managed = engine.installed()
    runtime = engine.python() is not None
    manifest = engine.manifest()
    compressed, installed = runtime_install.sizes(manifest)
    voices = voices_ready()
    dub_ready = runtime and m_ready and voices
    items = [
        _item("assets", "剧情与演出素材", a_ready, size, EST_ASSETS),
        _item("indexes", "索引", i_ready, 0 if light else indexes_bytes(), EST_INDEXES),
        _item("runtime", "配音运行环境", runtime, installed if managed else 0, compressed,
              optional=True, note=engine.title),
        _item("voices", "参考音色", voices, 0 if light else dir_bytes(config.VOICES, skip_top=(".cache",)),
              EST_VOICES, optional=True),
        _item("model", "配音模型", m_ready, 0 if light else model_bytes(), engines.ACTIVE.model.estimate, optional=True,
              note="用于「生成」页；没有它时阅读 / 演出照常，但生成配音不可用"),
    ]
    return {
        "ready": bool(a_ready and i_ready),
        "dubReady": dub_ready,
        "engine": {"key": engine.key, "title": engine.title, "managed": managed,
                   "installedBytes": installed, "downloadBytes": compressed,
                   "version": (manifest or {}).get("version", ""),
                   "mirror": (manifest or {}).get("mirror", "")},
        "reading": reading,
        "canRead": reading["ready"],
        "canBrowse": bool(reading["total"]),
        "catalog": catalog_updates.info(),
        "items": items,
        "disk": {
            "free": disk_free(config.ROOT),
            "total": _disk_total(),
        },
        "coreRequired": ["assets", "indexes"],
        "required": ["assets", "indexes"],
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
    # 磁盘扫描可能与下载完成重叠。旧扫描结束时不能把已失效的快照写回缓存。
    for _ in range(2):
        now = time.monotonic()
        with _status_lock:
            generation = _status_cache["generation"]
            data = _status_cache["data"]
            if data is not None and now - _status_cache["at"] < _STATUS_TTL:
                break
        data = _build(light=False)
        with _status_lock:
            if generation == _status_cache["generation"]:
                _status_cache.update(at=now, data=data)
                break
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
    def __init__(self, what: str, force: bool = False, scene_id: str = "", *, with_expressions: bool = False) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.archive = None
        self.imported = False
        self.what = what
        self.scene_id = scene_id
        self.selection: list[str] = []
        self.label = STEP_TITLES.get(what, "")
        if what in ("chapter", "book", "stage"):
            self.selection, name = _selection(what, scene_id)
            self.label += " · " + name
        self.force = bool(force)
        self.with_expressions = bool(with_expressions and what in ("core", "assets", "all"))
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
                "what": self.what, "imported": self.imported,
                "sceneId": self.scene_id, "label": self.label,
                "force": self.force, "withExpressions": self.with_expressions,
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


def _selection(what: str, scene_id: str) -> tuple[list[str], str]:
    from . import library
    if not isinstance(scene_id, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", scene_id):
        raise ValueError("请先选择本地目录中的章节")
    try:
        entry = library.entry(scene_id)
    except (OSError, ValueError):
        entry = None
    if not entry:
        raise ValueError("找不到章节，请先更新目录")
    if what == "stage" and not scene_id.startswith("ak_"):
        raise ValueError("这章没有独立演出")
    group = entry.get("groupId")
    if what == "book" and group:
        ids = [e["id"] for e in library.catalog_rows() if e.get("groupId") == group
               and e.get("categoryTitle") == entry.get("categoryTitle")]
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", sid) for sid in ids):
            raise ValueError("目录里的章节编号无效")
        return ids, entry.get("chapterTitle") or scene_id
    return [scene_id], entry.get("title_zh") or scene_id


def _steps_for(what: str) -> list[str]:
    if what in ("catalog", "chapter", "book", "stage"):
        return [what]
    if what == "reading":
        return ["reading", "indexes"]
    if what == "core":
        return ["assets", "indexes"]
    if what == "all":
        return list(STEP_KEYS)
    if what == "dub":
        return list(DUB_KEYS)
    if what in STEP_KEYS:
        return [what]
    raise ValueError(f"不认识的 setup 项：{what}")


def missing_dub():
    checks = {"runtime": engines.ACTIVE.python, "model": model_ready, "voices": voices_ready}
    return [STEP_TITLES[k] for k, check in checks.items() if not check()]


def updating_dub():
    running = _running_summary()
    return bool(running and running["what"] in (*DUB_KEYS, "all", "dub"))


def open_snapshot():
    from . import search
    with _JOBS_LOCK:
        if _ACTIVE and _ACTIVE.status in ("queued", "running"):
            raise ValueError("下载正在进行，请先停止任务或等它完成。")
        details = catalog_updates.install()
        invalidate_status()
        search.invalidate_indexes()
        catalog_updates.invalidate()
        return details


def _running_summary() -> dict | None:
    with _JOBS_LOCK:
        job = _ACTIVE
        if job is None or job.status not in ("queued", "running"):
            return None
        return {
            "id": job.id,
            "what": job.what, "withExpressions": job.with_expressions,
            "status": job.status,
            "phase": job.phase,
            "percent": round(job.percent, 1),
        }


def index_progress() -> dict | None:
    """准备页已在构建时，搜索页只订阅进度，不能启动第二个写入者。"""
    with _JOBS_LOCK:
        job = _ACTIVE
        if not job or job.status not in ("queued", "running"):
            return None
        entry = job.snapshot(1)["items"].get("indexes")
        if not entry or entry["status"] not in ("pending", "running"):
            return None
        return {"ready": False, "building": True, "percent": entry["percent"],
                "done": entry["done"], "total": entry["total"],
                "progress": entry["phase"] or "正在准备本地剧情"}


def start(what: str, force: bool = False, scene_id: str = "", *, archive=None,
          with_expressions: bool = False) -> dict:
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
        job = Job(what, force=force, scene_id=scene_id, with_expressions=with_expressions)
        if archive is not None:
            job.archive = archive
            job.imported = True
            job.label = "导入配音环境"
        JOBS[job.id] = job
        # 只保留最近 20 个
        for jid in list(JOBS)[:-20]:
            JOBS.pop(jid, None)
        _ACTIVE = job
    def run():
        try:
            _run(job)
        finally:
            if job.archive is not None:
                job.archive.close()
                job.archive = None

    threading.Thread(target=run, name=f"ts-setup-{job.id}", daemon=True).start()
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


def _popen(cmd: list[str], *, bulk: bool = False) -> subprocess.Popen:
    env = dict(os.environ)
    if bulk:
        env["TS_SETUP_BULK"] = "1"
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
    from . import library, search
    text_only = job.what == "reading" or (job.what == "indexes" and not assets_ready(light=True))
    if key == "reading":
        only, total = "reading", EST_READING
    elif key == "assets":
        only, total = "library,story,assets,simdata", EST_ASSETS
    elif key == "voices":
        only, total = "voices", EST_VOICES
    else:
        only = "indexes" if text_only else "indexes,thumbs"
        total = 2 if text_only else 3

    job.set_item(key, status="running", phase="启动下载…", total=total)
    job.phase = "启动下载…"
    job.set_item(key, unit="steps" if key == "indexes" else "bytes")

    cmd = [
        sys.executable, "-u", str(BOOTSTRAP),
        "--only", only, "--workers", "8", "--interval", "0.12", "--retries", "2",
    ]
    if text_only:
        cmd.append("--text-only")
    if key == "assets" and job.with_expressions:
        cmd.append("--with-expressions")
    if key == "reading":
        # 即使旧的完成记录还在，正文缺失也要重新核对。fetch_library 按分片版本续传。
        cmd.extend(["--force", "reading"])
    elif key == "assets":
        if job.force or not assets_ready(light=True):
            cmd.extend(["--force", only])
        elif job.with_expressions:
            # 已有基础素材的老用户也要重跑下载计划与演出索引。
            cmd.extend(["--force", "assets,simdata"])
    elif key == "voices":
        cmd.extend(["--force", "voices"])
    elif key == "indexes":
        # 正文、演出分片或音色映射改变后不能沿用旧索引。
        cmd.extend(["--force", only])
    def measured_bytes():
        if key == "voices":
            return dir_bytes(config.VOICES, skip_top=(".cache",))
        return dir_bytes(config.SCENE) if key == "reading" else assets_bytes()

    if key != "indexes":
        job.sample_bytes(key, measured_bytes(),
                         total, calc_speed=False)
    else:
        job.set_step_progress(key, 0, total, 0, 0)
    job.add_log("准备参数 " + " ".join(cmd[3:]))
    if job.cancelled:
        raise _Cancelled()
    proc = _popen(cmd, bulk=key == "assets")
    job.proc = proc
    if job.cancelled:
        _kill_proc(proc)
    step_info = {"index": 0, "count": total if key == "indexes" else 1, "name": ""}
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
            elif key in ("reading", "assets") and step_info["name"] in ("reading", "library"):
                progress = re.search(r"(\d+)/(\d+) errors=(\d+)", line)
                if progress:
                    n, count, errors = progress.groups()
                    phase = f"剧情分片 {n} / {count}" + (f" · {errors} 份需重试" if errors != "0" else "")
                    job.set_item(key, phase=phase)
                    job.phase = phase

    def monitor() -> None:
        while not stop.wait(2.0):
            try:
                if key in ("reading", "assets", "voices"):
                    size = measured_bytes()
                    job.sample_bytes(key, size, total)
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
        # 同一次批量任务可能已发布新目录和媒体，然后才断网或被取消。
        if key in ("reading", "assets", "voices"):
            library.invalidate_library()
        if key in ("reading", "assets", "indexes"):
            search.invalidate_indexes()
        invalidate_status()

    if job.cancelled:
        raise _Cancelled()
    if code != 0:
        raise _StepFailed(
            f"pipeline/bootstrap.py 退出码 {code}",
            _humanize(job, key),
        )
    if key == "voices":
        if not voices_ready():
            raise _StepFailed("参考音色未下载完整", "请重试以补齐音色和名称映射。")
        job.done = job.total = measured_bytes()
    elif key in ("reading", "assets"):
        info = reading_info()
        b = info["bytes"] if key == "reading" else assets_bytes()
        if not info["ready"] or (key == "assets" and not assets_ready(measured=b, allow_pending=True)):
            raise _StepFailed("素材仍有缺失", "请重试以补齐文件，已下载的正文会保留。")
        if key == "assets":
            from pipeline.fetch_library import publish_bulk_media
            publish_bulk_media(config.LIBRARY)
            library.invalidate_library()
        job.done, job.total = b, b
    else:
        if not indexes_ready():
            raise _StepFailed("索引未写入", "请检查剩余空间和目录写入权限，再重建索引。")
        job.done, job.total = step_info["count"], step_info["count"]
    job.set_item(key, status="done", percent=100.0, phase="完成", speed=0.0,
                 done=job.done, total=job.total)
    with job._lock:
        job.percent = _overall_percent(job, key, 100.0)


# ---------------------------------------------------------------- 执行：模型
def _run_runtime(job: Job) -> None:
    key = "runtime"
    job.set_item(key, status="running", phase="检查配音组件", unit="bytes")
    previous_phase, last_time, last_done = "", 0.0, 0

    def check():
        if job.cancelled:
            raise _Cancelled()

    def progress(phase, done, total):
        nonlocal previous_phase, last_time, last_done
        now = time.monotonic()
        if previous_phase == phase and now - last_time < 0.2 and done < total:
            return
        speed = max(0, done - last_done) / max(0.01, now - last_time) if previous_phase == phase else 0
        if previous_phase != phase:
            job.add_log(phase)
            job.set_item(key, phase=phase)
        previous_phase, last_time, last_done = phase, now, done
        unpacking = phase.startswith("解压")
        pct = (70 if unpacking else 0) + (30 if unpacking else 70) * done / max(1, total)
        job.set_step_progress(key, done, total, pct, speed)

    try:
        runtime_install.install(engines.ACTIVE, progress, check, source=job.archive)
    except (runtime_install.InstallError, OSError) as exc:
        raise _StepFailed("配音环境安装未完成", str(exc)) from exc
    job.set_item(key, status="done", percent=100.0, phase="完成", speed=0.0)
    job.percent = _overall_percent(job, key, 100)
    invalidate_status()


def _run_model(job: Job) -> None:
    model = engines.ACTIVE.model
    home = model.home()
    script = ROOT / "pipeline" / model.script
    job.set_item("model", status="running", phase="连接模型源…", total=engines.ACTIVE.model.estimate)
    job.phase = "连接模型源…"
    job.add_log(f"$ python pipeline/{model.script} --home {home}")

    cmd = [
        sys.executable, "-u", str(script),
        "--home", str(home),
        "--workers", "3",
        "--max-mbps", "80",
    ]
    if job.cancelled:
        raise _Cancelled()
    proc = _popen(cmd)
    job.proc = proc
    if job.cancelled:
        _kill_proc(proc)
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
                    total=int(d.get("total") or engines.ACTIVE.model.estimate),
                    phase=str(d.get("phase") or job.items["model"]["phase"] or "下载中"),
                )
                job.set_step_progress(
                    "model",
                    int(d.get("done") or 0),
                    int(d.get("total") or engines.ACTIVE.model.estimate),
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
        raise _StepFailed(f"pipeline/{model.script} 退出码 {code}", _humanize(job, "model"))
    if not model_ready():
        raise _StepFailed("模型文件不全", "请重试以校验并补齐模型文件。")
    job.set_item("model", status="done", percent=100.0, phase="完成", speed=0.0)
    with job._lock:
        job.percent = _overall_percent(job, "model", 100.0)
        job.total = max(job.total, engines.ACTIVE.model.estimate)
        job.done = job.total


# ---------------------------------------------------------------- 人话错误
def _humanize(job: Job, key: str) -> str:
    text = "\n".join(job.log[-60:])
    free = disk_free(ROOT)
    if key in ("catalog", "chapter", "book", "stage"):
        errors = [line[13:] for line in text.splitlines() if line.startswith("[user-error] ")]
        if errors:
            return errors[-1]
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


# ---------------------------------------------------------------- 按需下载
def _coverage_stamp() -> tuple[int, int] | None:
    try:
        st = (config.DATA / "assets" / "coverage_scenes.json").stat()
        return st.st_ino, st.st_mtime_ns
    except OSError:
        return None


def _stage_failure(job: Job, title: str, *, fresh_report: bool) -> str:
    from pipeline import fetch_library
    body = fetch_library.local_record(config.SCENE / (job.scene_id + ".json"), job.scene_id)
    if not body:
        return "本章正文未能保存或文件已损坏，演出尚未就绪。" + _humanize(job, "stage")
    reason = title + "失败"
    if fresh_report:
        try:
            report = json.loads((config.DATA / "assets" / "coverage_scenes.json").read_bytes())
            counts = report["scenes"][job.scene_id]["per_category"]
            labels = {"character": "立绘", "background": "背景", "image": "插画",
                      "music": "音乐", "audio": "音效", "expression": "表情"}
            missing = [f"{name} {n}" for key, name in labels.items()
                       if isinstance(n := counts.get(key, {}).get("missing"), int) and n > 0]
            if missing:
                reason = "演出还缺" + "、".join(missing)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            pass
    return "本章正文仍可阅读。" + reason + "。" + _humanize(job, "stage")


def _run_selection(job: Job) -> None:
    from . import library, search
    key = job.what
    scenes = [arg for sid in job.selection for arg in ("--scene", sid)]
    if key == "catalog":
        commands = [("获取剧情目录", "fetch_library.py", "--what", "catalog")]
    else:
        commands = [(f"保存正文 · {len(job.selection)} 章", "fetch_library.py", "--what", "reading", *scenes)]
        if key == "stage":
            # 最后才发布媒体记录。缺脚本或图片时，不向用户显示可播放。
            commands.extend([
                ("下载本章剧本", "fetch_story_text.py", *scenes),
                ("核对本章立绘、表情、插画和音乐", "fetch_assets.py",
                 "--require-complete", "--allow-missing-expressions", *scenes),
                ("更新本地演出资源表", "build_sim_data.py", "--out", str(config.DATA / "sim" / "sim-data.json")),
                ("保存本章演出记录", "fetch_library.py", "--what", "media", *scenes),
            ])
    for i, (title, script, *args) in enumerate(commands):
        if job.cancelled:
            raise _Cancelled()
        job.phase = title
        job.set_item(key, status="running", phase=title, unit="steps")
        job.set_step_progress(key, i, len(commands), i * 100 / len(commands), 0)
        previous = _coverage_stamp() if script == "fetch_assets.py" else None
        cmd = [sys.executable, "-u", str(ROOT / "pipeline" / script), *args]
        if key == "stage" and i == 0:
            cmd.insert(3, "--reuse-story")
        proc = _popen(cmd)
        job.proc = proc
        try:
            if job.cancelled:
                _kill_proc(proc)
            assert proc.stdout is not None
            with proc.stdout:
                for line in proc.stdout:
                    job.add_log(line)
                    if line.startswith("[phase] "):
                        job.phase = line[8:].strip()
                        job.set_item(key, phase=job.phase)
                    elif line.startswith("[result] "):
                        job.hint = line[9:].strip()
                    match = re.search(r"(\d+)/(\d+) errors=(\d+)", line)
                    if match:
                        part = int(match[1]) / max(1, int(match[2]))
                        job.set_step_progress(key, i, len(commands), (i + part) * 100 / len(commands))
            code = proc.wait()
        finally:
            job.proc = None
            library.invalidate_library()
            invalidate_status()
        if job.cancelled:
            raise _Cancelled()
        if code:
            if key == "stage":
                fresh = script == "fetch_assets.py" and _coverage_stamp() != previous
                hint = _stage_failure(job, title, fresh_report=fresh)
            else:
                hint = _humanize(job, key)
            raise _StepFailed(title + "失败", hint)
    if key == "catalog":
        catalog_updates.invalidate()
    if key == "catalog" and not reading_info()["total"]:
        raise _StepFailed("目录为空", "请检查网络后重试。")
    if any(not (config.SCENE / (sid + ".json")).is_file() for sid in job.selection):
        raise _StepFailed("部分正文缺失", "请重试以补齐正文。")
    if key == "stage" and not library.media_path(job.scene_id):
        raise _StepFailed("没有本章演出数据", "仍可阅读正文。")
    if key == "stage":
        try:
            coverage = portrait_coverage(job.scene_id)
            job.set_item(key, portraits=coverage)
            missing = coverage["expression"]["missing"]
            if missing:
                job.hint = f"本章可播放，还有 {missing} 张表情未下载。可在章节列表检查并补齐。"
        except ValueError as exc:
            job.hint = str(exc)
        if job.hint:
            job.add_log(job.hint)
    search.invalidate_indexes()
    job.set_item(key, status="done", done=len(commands), total=len(commands), percent=100, phase="完成")


# ---------------------------------------------------------------- 主流程
def _run(job: Job) -> None:
    job.status = "running"
    for key in list(job.items):
        if job.cancelled:
            break
        try:
            checks = {"runtime": engines.ACTIVE.python, "model": model_ready, "voices": voices_ready}
            if key in checks and job.what in ("all", "dub") and checks[key]():
                job.set_item(key, status="done", percent=100.0, phase="复用已安装组件")
                job.percent = _overall_percent(job, key, 100)
                continue
            if key in ("reading", "assets", "indexes", "voices"):
                _run_bootstrap(job, key)
            elif key == "runtime":
                _run_runtime(job)
            elif key == "model":
                _run_model(job)
            else:
                _run_selection(job)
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
            if ((job.what == "all" and key in DUB_KEYS and done_required)
                    or (key == "indexes" and reading_info()["ready"])):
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
