"""泰拉故事 —— 离线剧情播放器后端。

跑法（用 GLM 那个环境，它自带 fastapi/uvicorn/soundfile）:
    F:\\commuting\\envs\\glm\\Scripts\\python.exe -m uvicorn app:app --port 7861
"""
from __future__ import annotations

import asyncio
import tempfile
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from starlette.requests import ClientDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from terrastory import config, library, search, engines, runtime_install, portrait_assets
from terrastory import setup as setup_mod, catalog_updates


@asynccontextmanager
async def lifespan(_app):  # noqa: ANN001
    """启动即自检搜索索引：缺失 / 过期 / 版本不符 → 后台线程自己重建。

    这样「索引未构建」永远不会以报错形式甩给用户 —— 构建期间 /api/search
    回 building 状态，/api/search/status 报进度。桌面端由 main.js 拉起本
    进程，用户不需要跑任何命令。
    """
    # 空库首启不抢跑建索引，防止在下载正文前留下空的拼音索引。
    if not library.has_catalog() or not next(config.SCENE.glob("*.json"), None):
        yield
        return
    try:
        info = search.ensure_ready_async(reason="应用启动自检")
        print(f"[search] 启动自检：{info}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[search] 启动自检失败（不影响其它接口）：{e!r}", flush=True)
    try:
        pinfo = search.ensure_pinyin_ready_async()
        print(f"[search] 拼音索引自检：{pinfo}", flush=True)
        threading.Thread(target=search.warm_pinyin, name="ts-pinyin-warm", daemon=True).start()
    except Exception as e:  # noqa: BLE001
        print(f"[search] 拼音索引自检失败（不影响搜索）：{e!r}", flush=True)
    yield


_version_file = config.ROOT / "VERSION"
if not _version_file.is_file():  # 便携包中 app/ 与 VERSION 同级
    _version_file = config.ROOT.parent / "VERSION"
app = FastAPI(title="泰拉故事", version=_version_file.read_text(encoding="utf-8").strip(), lifespan=lifespan)

# 桌面端用 file:// 加载 web/ 页面，页面里的 fetch 是跨源请求（Origin: null），
# 必须放开 CORS；进程只监听 127.0.0.1，不对外暴露。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# ---------------------------------------------------------------- 配音任务
JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_DUB_ENV_KEYS = (
    "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "OMP_NUM_THREADS",
    "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "TEMP", "TMP", "HF_HUB_OFFLINE",
)


def _stop_dub_process(proc) -> None:
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            if proc.poll() is None:
                proc.kill()


def _run_job(
    job_id: str,
    scene_id: str,
    lang: str,
    limit: int,
    force: bool = False,
    cast_map: dict | None = None,
    only_speakers: list[str] | None = None,
) -> None:
    j = JOBS[job_id]
    cast_file = None
    p = None
    try:
        if j.get("cancelled"):
            return
        cmd = [
            *engines.ACTIVE.command(),
            "--scene-id",
            scene_id,
            "--lang",
            lang,
        ]
        if limit:
            cmd += ["--limit", str(limit)]
        if force:
            cmd.append("--force")
        if only_speakers:
            cmd += ["--only-speakers", ",".join(only_speakers), "--force-targets"]
        # 自定义音色映射：写进 _cache（data/ 只读），生成完即删。
        if cast_map:
            cast_dir = config.ROOT / "_cache" / "cast"
            cast_dir.mkdir(parents=True, exist_ok=True)
            cast_file = cast_dir / f"{job_id}.json"
            cast_file.write_text(
                json.dumps(cast_map, ensure_ascii=False), encoding="utf-8"
            )
            cmd += ["--cast-file", str(cast_file)]
        env = {
            "PATH": str(Path(cmd[0]).parent),
            **engines.ACTIVE.model.worker_env(),
            **{key: os.environ[key] for key in _DUB_ENV_KEYS if key in os.environ},
            "SYSTEMROOT": "C:/WINDOWS",
            "HF_MODULES_CACHE": str(config.ROOT / "_cache" / "hf_modules"),
            "HF_HOME": str(config.ROOT / "_cache" / "hf"),
            "PYTHONIOENCODING": "utf-8",
        }
        if only_speakers:
            j["onlySpeakers"] = list(only_speakers)
        with _JOBS_LOCK:
            if j.get("cancelled"):
                return
            j.update(startedAt=time.time(), status="running", phase="正在启动")
        p = subprocess.Popen(
            cmd,
            cwd=str(config.ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
        )
        # 取消可能发生在 Popen 尚未返回时。注册进程和读取取消标记须与取消接口互斥。
        with _JOBS_LOCK:
            j.update(pid=p.pid, _proc=p)
            cancelled = j.get("cancelled")
        if cancelled:
            _stop_dub_process(p)
        for line in p.stdout or []:
            line = line.rstrip()
            if not line:
                continue
            j["log"].append(line)
            if len(j["log"]) > 400:
                j["log"] = j["log"][-400:]
            if line.startswith("  ") and "/" in line and line.strip().split("/")[0].isdigit():
                try:
                    a, b = line.strip().split(" ")[0].split("/")
                    j["done"], j["total"] = int(a), int(b)
                except Exception:  # noqa: BLE001
                    pass
            with _JOBS_LOCK:
                if j.get("cancelled"):
                    continue
                if line.startswith("[glm] ready"):
                    j["phase"] = "模型已载入"
                if line.startswith("[cast]"):
                    j["phase"] = "已应用音色映射" if "自定义映射" in line else "准备就绪"
        p.wait()
        j["returncode"] = p.returncode
    except Exception as e:  # noqa: BLE001
        j["error"] = str(e)
        if p is not None:
            _stop_dub_process(p)
            p.wait()
    finally:
        if cast_file:
            try:
                cast_file.unlink(missing_ok=True)
            except OSError:
                pass
        with _JOBS_LOCK:
            j.pop("_proc", None)
            status = "done" if j.get("returncode") == 0 else "failed"
            if j.get("cancelled"):
                status = "cancelled"
            phase = {"done": "完成", "failed": "生成失败", "cancelled": "已取消"}[status]
            j.update(status=status, phase=phase, finishedAt=time.time())


def _pick_cast(body: dict) -> dict | None:
    """兼容两种 body：{"cast": {...}, "limit": 5} 或直接 {...说话人: charId}。"""
    if not isinstance(body, dict):
        return None
    raw = body.get("cast")
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
    plain = {str(k): str(v) for k, v in body.items() if isinstance(v, str) and k != "lang"}
    return plain or None


@app.post("/api/dub/{scene_id}")
async def start_dub(
    scene_id: str,
    lang: str = "zh",
    limit: int = 0,
    force: bool | None = None,
    payload: dict | None = Body(default=None),
):
    """启动整章配音。

    POST body 可选（不传 = 原行为，走 library.voice_for 默认音色）：
        {"cast": {"旁白": "_npc", "塔妮": "char_4235_thumpy"}, "limit": 5, "force": true}
    也可以直接把映射放在顶层（见 _pick_cast）。
    force:  true = 全部重生成；false = 只补未生成；None = 旧行为
            （有 index.json 且没给 limit 时自动 --force）。
    """
    if not (config.SCENE / f"{scene_id}.json").is_file():
        raise HTTPException(404, "章节未镜像")
    missing = setup_mod.missing_dub()
    if missing or setup_mod.updating_dub():
        reason = "请先在下载管理中准备" + "、".join(missing) if missing else "配音组件正在更新"
        raise HTTPException(409, reason)
    body = payload if isinstance(payload, dict) else {}
    cast_map = _pick_cast(body)
    if "limit" in body and not limit:
        try:
            limit = max(0, int(body.get("limit") or 0))
        except Exception:  # noqa: BLE001
            pass
    if "lang" in body and isinstance(body.get("lang"), str):
        lang = body["lang"] or lang
    if "force" in body and force is None:
        force = bool(body.get("force"))
    only_speakers = None
    raw_only = body.get("onlySpeakers")
    if isinstance(raw_only, str):
        only_speakers = [x.strip() for x in raw_only.split(",") if x.strip()]
    elif isinstance(raw_only, list):
        only_speakers = [str(x).strip() for x in raw_only if str(x).strip()]
    if only_speakers:
        do_force = False          # 只重配指定角色，其余原样保留
    elif force is None:
        # 已经配过音还点「重新生成」= 想整章重做（比如 TN 改了），要带 --force，
        # 否则 gen_chapter 会因为文件已存在而全部跳过。
        do_force = (config.AUDIO / scene_id / "index.json").is_file() and not limit
    else:
        do_force = bool(force)
    # 多个页面也只能占用一份模型显存。相同章节复用原来的进度。
    with _JOBS_LOCK:
        for jid, j in JOBS.items():
            if j["status"] not in ("queued", "running"):
                continue
            if j["sceneId"] == scene_id:
                return {"jobId": jid, "status": j["status"], "reused": True}
            raise HTTPException(409, f"章节 {j['sceneId']} 正在配音，请等它结束或先取消任务")
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {
            "id": job_id,
            "sceneId": scene_id,
            "lang": lang,
            "status": "queued",
            "phase": "排队中",
            "done": 0,
            "total": 0,
            "limit": limit,
            "force": do_force,
            "castOverride": cast_map or {},
            "log": [],
        }
    try:
        threading.Thread(
            target=_run_job,
            args=(job_id, scene_id, lang, limit, do_force, cast_map, only_speakers),
            daemon=True,
        ).start()
    except Exception as exc:
        with _JOBS_LOCK:
            JOBS[job_id].update(status="failed", phase="生成失败", error=str(exc), finishedAt=time.time())
        raise HTTPException(500, "配音任务启动失败") from exc
    return {"jobId": job_id, "status": "queued", "force": do_force,
            "onlySpeakers": only_speakers or [], "cast": cast_map or {}}


@app.delete("/api/audio/{scene_id}")
def delete_audio(scene_id: str):
    """删掉整章配音（wav + index.json），不碰素材。"""
    if not scene_id or "/" in scene_id or "\\" in scene_id or scene_id.startswith("."):
        raise HTTPException(400, "非法章节 id")
    d = config.AUDIO / scene_id
    if not d.is_dir():
        return {"ok": True, "deleted": 0, "files": 0, "note": "本来就没有配音"}
    for jid, j in JOBS.items():
        if j["sceneId"] == scene_id and j["status"] in ("queued", "running"):
            raise HTTPException(409, "这一章正在生成，先取消任务")
    files = 0
    size = 0
    for f in d.rglob("*"):
        if f.is_file():
            files += 1
            size += f.stat().st_size
    shutil.rmtree(d)
    return {"ok": True, "deleted": size, "files": files}


@app.get("/api/jobs")
def jobs_list(scene: str = "", active: bool = True):
    """列出任务。`?scene=<id>` 用来在刷新/切页回来后重新接上正在跑的任务。

    没有这个接口的话，页面一刷新就丢了 jobId，看起来像「任务没了」，
    实际后端和显卡还在跑（用户以为成了孤儿进程）。
    """
    out = []
    for j in JOBS.values():
        if scene and j.get("sceneId") != scene:
            continue
        if active and j.get("status") not in ("queued", "running"):
            continue
        out.append({
            "id": j.get("id"), "sceneId": j.get("sceneId"), "status": j.get("status"),
            "phase": j.get("phase"), "done": j.get("done"), "total": j.get("total"),
            "startedAt": j.get("startedAt"), "onlySpeakers": j.get("onlySpeakers"),
        })
    out.sort(key=lambda x: x.get("startedAt") or 0, reverse=True)
    return {"jobs": out, "count": len(out)}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, tail: int = 12):
    j = JOBS.get(job_id)
    if not j:
        raise HTTPException(404, "没有这个任务")
    out = {k: v for k, v in j.items() if k != "log" and not k.startswith("_")}
    out["logTail"] = j["log"][-max(1, min(tail, 200)):]
    out["logCount"] = len(j["log"])
    return out


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    with _JOBS_LOCK:
        j = JOBS.get(job_id)
        if not j:
            raise HTTPException(404, "没有这个任务")
        if j["status"] not in ("queued", "running"):
            return {"jobId": job_id, "status": j["status"], "cancelRequested": False}
        j["cancelled"] = True
        j["phase"] = "正在取消"
        p = j.get("_proc")
    _stop_dub_process(p)
    return {"jobId": job_id, "status": j["status"], "cancelRequested": True}


# ---------------------------------------------------------------- 首启准备
# 下载 / 建索引搬到应用自己的界面（web/setup.html）：Electron 启动后先问
# /api/setup/status，缺东西就加载准备页，不再弹 Win32 对话框。
@app.get("/api/setup/status")
def api_setup_status(light: bool = False):
    """{ready, items[], disk{free,total}, required[], running}.

    阅读及演出不依赖配音环境。dubReady 单独表示可以生成配音。
    ``light=1`` 只判 ready 不量体积，Electron 启动时用它快速决定加载哪一页。
    """
    return setup_mod.status(light=light)


@app.post("/api/setup/catalog-seed")
def api_catalog_seed(request: Request):
    if request.headers.get("origin") not in (None, "null", str(request.base_url).rstrip("/")):
        raise HTTPException(403, "请在本机打开剧情目录")
    try:
        return {"catalog": setup_mod.open_snapshot()}
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from None


@app.get("/api/setup/catalog-check")
def api_catalog_check():
    return catalog_updates.check()


_portrait_check_lock = threading.Lock()


@app.get("/api/setup/portraits")
def api_setup_portraits(request: Request, sceneId: str = ""):
    """只在用户明确点检查时核对立绘和表情。全库扫描不进入启动和轮询路径。"""
    if request.headers.get("origin") not in (None, "null", str(request.base_url).rstrip("/")):
        raise HTTPException(403, "请在本机应用中检查素材")
    if not _portrait_check_lock.acquire(blocking=False):
        raise HTTPException(409, "正在核对立绘，请稍后重试")
    try:
        return setup_mod.portrait_coverage(sceneId)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    finally:
        _portrait_check_lock.release()


@app.post("/api/setup/start")
async def api_setup_start(request: Request, what: str = "core", force: bool = False,
                    payload: dict | None = Body(default=None)):
    """批量任务可选 reading/core/all。catalog 只取目录，chapter/book/stage 按 sceneId 选章。

    ``force=true``：素材步骤重新检查（剧情更新 / 素材缺失或损坏时用）；
    fetch_* 本身幂等，已下好的文件不会重下，只补新增 / 缺失 / 损坏的。
    已有任务在跑时复用（``reused: true``），不会起第二套 bootstrap 抢 data/。
    """
    if isinstance(payload, dict):
        if payload.get("what"):
            what = str(payload["what"])
        if "force" in payload:
            force = bool(payload.get("force"))
    if what.strip().lower() in (*setup_mod.DUB_KEYS, "dub", "all"):
        _require_local_idle(request)
    try:
        target = payload.get("sceneId", "") if isinstance(payload, dict) else ""
        expressions = isinstance(payload, dict) and payload.get("withExpressions") is True
        return setup_mod.start(what, force=force, scene_id=target, with_expressions=expressions)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


def _require_local_idle(request: Request):
    origin = request.headers.get("origin")
    if origin not in (None, "null", str(request.base_url).rstrip("/")):
        raise HTTPException(403, "只能在本机应用管理配音组件")
    if any(j["status"] in ("queued", "running") for j in JOBS.values()):
        raise HTTPException(409, "请先等待配音任务结束")


_import_lock = asyncio.Lock()


@app.post("/api/setup/import-runtime")
async def import_runtime(request: Request):
    """只接收用户选中的 ZIP 字节，不接受客户端指定的文件路径或下载地址。"""
    _require_local_idle(request)
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "仅可从本机导入环境")
    total, raw = runtime_install.sizes(engines.ACTIVE.manifest())
    if not total or request.headers.get("content-length") != str(total):
        raise HTTPException(400, "文件大小不符，请选择完整的配音环境 ZIP")
    if _import_lock.locked() or setup_mod.updating_dub():
        raise HTTPException(409, "请等待当前配音组件任务结束")
    async with _import_lock:
        root = config.ENGINE_ROOT
        root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(root).free < total + raw + 128 * runtime_install.BLOCK:
            raise HTTPException(409, "导入和解压环境需要约 8 GB 可用空间")
        # 在程序目录临时保存，断开、取消或任务结束即关闭并释放，不改动用户选中的文件。
        archive = tempfile.TemporaryFile(dir=root)
        try:
            received = 0
            async for block in request.stream():
                received += len(block)
                if received > total:
                    raise HTTPException(400, "环境包超过预期大小")
                if block:
                    await asyncio.to_thread(archive.write, block)
            if received != total:
                raise HTTPException(400, "文件不完整，请重新选择")
            _require_local_idle(request)
            result = setup_mod.start("runtime", archive=archive)
            if result["reused"]:
                raise HTTPException(409, "已有下载任务，请等它结束后重新导入")
            archive = None  # 后台安装线程接管临时文件
            return result
        except ClientDisconnect as exc:
            raise HTTPException(400, "环境包传输中断，未开始安装") from exc
        except OSError as exc:
            raise HTTPException(409, "读取环境包失败，请检查剩余空间和目录权限") from exc
        finally:
            if archive is not None:
                archive.close()


@app.post("/api/setup/remove-runtime")
async def remove_runtime(request: Request, payload: dict = Body(...)):
    _require_local_idle(request)
    if payload.get("confirm") != engines.ACTIVE.key or setup_mod.updating_dub():
        raise HTTPException(409, "请确认组件并等待安装任务结束")
    try:
        runtime_install.uninstall(engines.ACTIVE)
    except (OSError, runtime_install.InstallError) as exc:
        raise HTTPException(409, str(exc)) from exc
    setup_mod.invalidate_status()
    return {"removed": engines.ACTIVE.key}


@app.get("/api/setup/job/{job_id}")
def api_setup_job(job_id: str, tail: int = 80):
    """{status, phase, percent, done, total, speed, logTail[], items{...}, error, hint}"""
    snap = setup_mod.get_job(job_id, tail=tail)
    if snap is None:
        raise HTTPException(404, "没有这个准备任务")
    return snap


@app.post("/api/setup/job/{job_id}/cancel")
def api_setup_cancel(job_id: str):
    """取消任务：杀整棵子进程树（bootstrap / fetch_model 的所有下载进程）。"""
    out = setup_mod.cancel(job_id)
    if out is None:
        raise HTTPException(404, "没有这个准备任务")
    return out


# ---------------------------------------------------------------- 目录 / 章节
@app.get("/api/catalog")
def api_catalog():
    return library.catalog()


@app.get("/api/boot")
def api_boot():
    """浏览器 / uvicorn 模式的启动快照，对齐 desktop/dev-server.js 的 /api/boot。

    桌面版走 Electron IPC（ts:boot），不需要这个接口；但源码里直接用 uvicorn +
    浏览器打开 web/ 时，web/app.js 会先探测 /api/boot。缺了它就会退化到
    /api/catalog + /api/health —— 那条路径拿不到 hasMedia，演出页列表是空的。
    """
    if not library.has_catalog():
        return {"mode": "uvicorn", "needsSetup": True, "catalog": [], "stats": {}, "progress": {"scenes": {}}}
    cat = library.catalog()
    entries: list[dict] = []
    for c in cat["categories"]:
        for g in c["groups"]:
            for ch in g["chapters"]:
                entries.append(
                    {
                        "id": ch["id"],
                        "title": ch["title"],
                        "chapter": g["title"],
                        "chapterEn": g["titles"].get("en"),
                        "category": c["title"],
                        "groupId": g["id"],
                        "publishedAt": g.get("publishedAt", 0),
                        "catalogOrder": ch.get("catalogOrder", 0),
                        "tag": ch.get("tag") or "",
                        "seq": ch.get("seq") or 0,
                        "total": ch.get("total") or 1,
                        "langs": ch.get("langs") or ["zh"],
                        "hasMedia": bool(ch.get("hasMedia")),
                        "hasScene": bool(ch.get("hasScene")),
                        "hasAudio": bool(ch.get("hasAudio")),
                        "audioStatus": ch.get("audioStatus"),
                    }
                )
    st = search.search_status()
    return {
        "mode": "uvicorn",
        "textOnly": not (config.VOICES / "_npc.wav").is_file(),
        "canDownload": True,
        # 首页和故事详情只读媒体记录。经典播放器还需要立绘定位表等接口。
        "media": False,
        "assets": (config.DATA / "assets").is_dir(),
        "sfx": False,
        "stats": {
            "chapters": cat.get("chapter_count") or len(entries),
            "scenes": sum(1 for e in entries if e["hasScene"]),
            "media": sum(1 for e in entries if e["hasMedia"]),
            "dubbed": sum(1 for e in entries if e["hasAudio"]),
            "assets": 0,
        },
        "catalog": entries,
        "progress": {"scenes": {}},
        "search": {"ready": st.get("ready"), "building": st.get("building")},
    }


@app.get("/api/voices")
def api_voices():
    refs = []
    for w in sorted(config.VOICES.glob("*.wav")):
        t = w.with_suffix(".txt")
        refs.append(
            {
                "id": w.stem,
                "dur": None,
                "hasText": t.is_file(),
                "text": t.read_text(encoding="utf-8").strip()[:60] if t.is_file() else "",
            }
        )
    return {"voices": refs, "count": len(refs)}


@app.get("/api/media/{scene_id}")
def api_media(scene_id: str):
    """目录和活动页只读演出记录，不计算配音计划。"""
    if not library.entry(scene_id):
        raise HTTPException(404, "未知章节")
    data = library.media(scene_id)
    return {"ok": True, "available": bool(data), "lines": (data or {}).get("graph", {}).get("lines", [])}


@app.get("/api/scene/{scene_id}")
def api_scene(scene_id: str, lang: str = "zh", preview: bool = False):
    try:
        sc = library.scene(scene_id)
    except FileNotFoundError:
        raise HTTPException(404, "章节未镜像") from None
    e = library.entry(scene_id) or {}
    cast = None if preview else library.build_cast(scene_id, lang)
    audio = library.read_audio(config.AUDIO / scene_id)
    return {
        "id": scene_id,
        "entry": e,
        "title": e.get("title_zh") or scene_id,
        "chapter": e.get("chapterTitle"),
        "category": e.get("categoryTitle"),
        "tag": e.get("tag"),
        "seq": e.get("sequencePosition"),
        "total": e.get("sequenceTotal"),
        "sourceProvider": sc.get("sourceProvider"),
        "langs": ["zh"] if sc.get("sourceProvider") == "gamedata" else e.get("availableLanguages") or ["zh"],
        "lines": library.playback_lines(scene_id),
        "hasMedia": not scene_id.startswith("is_") and library.media(scene_id) is not None,
        "cast": cast,
        "audio": audio,
        "hasAudio": bool(audio and audio["items"]),
    }


@app.get("/api/voice/{vid}/preview")
def api_voice_preview(vid: str):
    """参考音色试听：直接回 data/voices/<vid>.wav。"""
    if "/" in vid or "\\" in vid or vid.startswith("."):
        raise HTTPException(400, "非法音色 id")
    p = (config.VOICES / f"{vid}.wav").resolve()
    base = config.VOICES.resolve()
    if not str(p).startswith(str(base)) or not p.is_file():
        raise HTTPException(404, "没有这个音色")
    return FileResponse(p, media_type="audio/wav", headers={"Cache-Control": "max-age=86400"})


@app.get("/api/audio/{scene_id}/{fname}")
def api_audio(scene_id: str, fname: str):
    # 演出宿主页（web/sim/sim-voice.js）在浏览器模式下按 /api/audio/<scene>/index.json
    # 取逐句配音索引；Electron 是 tstory://audio/<scene>/index.json 直接读盘。
    # 只放行 index.json 和 .wav，仍然锁死在 data/audio/<scene>/ 里。
    if "/" in fname or "\\" in fname or not (fname.endswith(".wav") or fname == "index.json"):
        raise HTTPException(400, "非法文件名")
    p = (config.AUDIO / scene_id / fname).resolve()
    base = (config.AUDIO / scene_id).resolve()
    if not str(p).startswith(str(base)) or not p.is_file():
        raise HTTPException(404, "没有这个音频")
    if fname == "index.json":
        index = library.read_audio(base)
        if index is None:
            raise HTTPException(404, "配音索引不可用")
        return JSONResponse(index, headers={"Cache-Control": "no-store"})
    return FileResponse(p, media_type="audio/wav", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- 配音配置 / 搜索
def _audio_summary(scene_id: str) -> dict | None:
    d = library.read_audio(config.AUDIO / scene_id)
    if not d:
        return None
    items = d.get("items") or []
    dist: dict[str, int] = {}
    for it in items:
        v = it.get("voice") or "?"
        dist[v] = dist.get(v, 0) + 1
    return {
        "generatedAt": d.get("generatedAt"),
        "count": len(items),
        "expectedTotal": d.get("expectedTotal"),
        "totalDur": d.get("totalDur"),
        "lang": d.get("lang"),
        "engine": d.get("engine"),
        "voices": dict(sorted(dist.items(), key=lambda kv: -kv[1])),
    }


@app.post("/api/cast/{scene_id}")
def api_cast(scene_id: str, payload: dict | None = Body(default=None)):
    """章节的说话人清单 + 可选音色列表 + 当前配音分布。

    body 可选：{"lang": "zh", "cast": {"塔妮": "char_..."}}。
    传 cast 时 speakers[*].voice / items 会按映射重算（用于生成前预览）。
    """
    if not (config.SCENE / f"{scene_id}.json").is_file():
        raise HTTPException(404, "章节未镜像")
    body = payload if isinstance(payload, dict) else {}
    lang = body.get("lang") if isinstance(body.get("lang"), str) else "zh"
    mapping = _pick_cast(body)
    try:
        base = library.cast_summary(scene_id, lang)
        applied = library.cast_summary(scene_id, lang, mapping) if mapping else base
        cast = library.apply_cast_override(library.build_cast(scene_id, lang), mapping)
    except FileNotFoundError:
        raise HTTPException(404, "章节未镜像") from None
    audio = _audio_summary(scene_id)
    return {
        "ok": True,
        **applied,
        "defaultVoices": {r["speaker"]: r["voice"] for r in base["speakers"]},
        "voiceOptions": library.voice_catalog(),
        "audio": audio,
        "hasAudio": bool(audio and audio["count"]),
        "items": cast["items"],
    }


def _search_building(state: dict | None = None) -> JSONResponse:
    """索引正在建（或刚触发建）：200 + building 状态，绝不 4xx/5xx 甩给前端。"""
    st = setup_mod.index_progress() or search.search_status()
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "building": True,
            "progress": st.get("progress") or "正在构建索引…",
            "percent": int(st.get("percent") or 0),
            "done": int(st.get("done") or 0),
            "total": int(st.get("total") or 0),
            "reason": st.get("reason"),
            "q": "",
            "results": [],
            "suggest": [],
            "matched": 0,
            "truncated": False,
            "tookMs": 0,
            "stats": st.get("info") or {},
            "filters": {},
        },
    )


@app.get("/api/search")
def api_search(
    q: str = "",
    category: str = "",
    dubbed: bool | None = None,
    lang: str = "",
    limit: int = 50,
    per_chapter: int = 2,
    pinyin: int | None = None,
):
    """全站搜索。

    索引没就绪时不是报错：返回 ``{building: true, progress, percent}``，
    前端显示进度条并轮询 /api/search/status，建完自动刷新结果。

    ``pinyin=1`` 强制附带拼音建议（默认只在字面命中 <5 时自动跑），
    ``pinyin=0`` 关闭建议。
    """
    if setup_mod.index_progress():
        return _search_building()
    try:
        s = search.get_searcher()
    except search.IndexBuilding as e:
        return _search_building(e.state)
    except search.IndexNotReady as e:
        search.ensure_ready_async(reason=str(e) or "首次搜索时索引不可用")
        return _search_building(e.state)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"搜索索引加载失败：{e}") from None
    want = None if pinyin is None else bool(pinyin)
    return {
        "ok": True,
        "building": False,
        **s.search(
            q,
            category=category,
            dubbed=dubbed,
            lang=lang,
            limit=limit,
            per_chapter=per_chapter,
            pinyin=want,
        ),
    }


@app.get("/api/search/status")
def api_search_status():
    """{ready, building, progress, percent, docs, chapters, builtAt, ...}"""
    progress = setup_mod.index_progress()
    if progress:
        return progress
    state = search.search_status()
    if not state["ready"] and not state["building"] and not state.get("error") and next(config.SCENE.glob("*.json"), None):
        search.ensure_ready_async(reason="更新已下载章节的搜索索引")
        search.ensure_pinyin_ready_async(force=True)
        state = search.search_status()
    return state


@app.post("/api/search/rebuild")
def api_search_rebuild():
    """手动重建索引（界面上「重试构建」用；正常不需要）。"""
    return setup_mod.index_progress() or search.ensure_ready_async(force=True, reason="界面请求重建")


@app.get("/api/health")
def health():
    n_scene = len(list(config.SCENE.glob("*.json")))
    n_media = len(library.playable_media_ids())
    st = search.search_status()
    return {
        "ok": True,
        "scenes": n_scene,
        "media": n_media,
        "voices": len(list(config.VOICES.glob("*.wav"))),
        "thumbs": len(list(THUMBS.glob("*.webp"))) if THUMBS.is_dir() else 0,
        "audioChapters": len(library.audio_snapshot()),
        "glm": str(engines.ACTIVE.python() or ""),
        "glmExists": engines.ACTIVE.python() is not None,
        "searchIndex": search.INDEX_PATH.is_file(),
        "pinyinIndex": search.PINYIN_PATH.is_file(),
        "search": {
            "ready": st["ready"],
            "building": st["building"],
            "progress": st["progress"],
            "percent": st["percent"],
            "docs": st["docs"],
            "chapters": st["chapters"],
            "builtAt": st["builtAt"],
        },
        "pinyin": st.get("pinyin") or {},
    }


# ---------------------------------------------------------------- 立绘（缩略图 / 反查）
# 生成页的角色列表里全是「工程部干员」「好心的路人」「？？？」这类剧本标签，光看名字
# 根本对不上是谁。浮层要显示的是**这一章**这个说话人在屏幕上用过的立绘 —— 同一个标签
# 换个章节指的很可能是另一个人，所以反查必须以章节为作用域，不能全局按名字查。
CHARS = config.DATA / "assets" / "characters"   # 每个角色一个目录，里面是 1–8 个变体 PNG
THUMBS = config.DATA / "thumbs"                 # pipeline/build_thumbs.py 的产物

_SPRITE_ID = re.compile(r"^[A-Za-z0-9_$\-]{1,120}$")
_SCENE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,160}$")
_ART_SUFFIX = re.compile(r"[#$].*$")       # avg_4235_thumpy_1#11$1 → avg_4235_thumpy_1
_ART_EXPR = re.compile(r"-\d+$")           # 少数素材带 -1/-2 表情后缀
_DIR_ID = re.compile(r"^(?:avg_)?(?:char_)?(\d{1,6})_([A-Za-z0-9]+)")
_CHAR_ID = re.compile(r"^char_(\d{1,6})_([A-Za-z0-9]+?)(?:_\d+)?$")


@lru_cache(maxsize=1)
def _sprite_dirs() -> dict[str, str]:
    """小写目录名 → 真实目录名（立绘 id 大小写不稳，如 AVG_char_501_Durin_1）。"""
    if not CHARS.is_dir():
        return {}
    return {p.name.lower(): p.name for p in CHARS.iterdir() if p.is_dir()}


def _sprite_of_art(art: str | None) -> str | None:
    """speakerArt → 立绘目录名：去掉 #N / $M 后缀，再按大小写不敏感查目录。"""
    a = _ART_SUFFIX.sub("", (art or "").strip())
    if not a:
        return None
    dirs = _sprite_dirs()
    hit = dirs.get(a.lower())
    if hit:
        return hit
    base = _ART_EXPR.sub("", a)
    return dirs.get(base.lower()) if base != a else None


def _thumb_path(sprite: str) -> Path:
    return THUMBS / f"{sprite}.webp"


def _thumb_url(sprite: str) -> str | None:
    """缩略图存在才给 url：脚本没跑过时前端就只显示名字 + 提示，不白打一串 404。"""
    return f"/api/thumb/{sprite}" if _thumb_path(sprite).is_file() else None


@lru_cache(maxsize=1)
def _thumb_dims() -> dict[str, dict]:
    """sprite → {w, h}（build_thumbs 写的 index.json）。前端拿它给 <img> 写死宽高，
    图片没到之前就占好位置，浮层不会抖一下。"""
    try:
        raw = json.loads((THUMBS / "index.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return {
        k: {"w": int(v.get("w") or 0), "h": int(v.get("h") or 0)}
        for k, v in raw.items()
        if isinstance(v, dict)
    }


def _portrait_item(sprite: str, lines: int) -> dict:
    url = _thumb_url(sprite)
    dims = _thumb_dims().get(sprite) or {}
    return {
        "sprite": sprite,
        "lines": lines,
        "thumb": url is not None,
        "url": url,
        "w": dims.get("w") or 0,
        "h": dims.get("h") or 0,
    }


def _speaker_key(row: dict) -> str:
    """台词行 → 生成页的角色列表 key（无说话人的归「旁白」）。"""
    name = (row.get("spk_zh") or "").strip()
    if not name:
        name, _ = library.speaker_of(row)
    return library.cast_group(name)


@lru_cache(maxsize=16)
def _scene_sprites(scene_id: str) -> dict[str, list[tuple[str, int]]]:
    """本章 说话人 → [(立绘目录, 句数)]，按句数降序。

    取数和 build_cast 同一条链路（playback_lines = 正文 + 演出数据合并后按 line id
    对齐），所以 key（「塔妮」「？？？」「旁白」）和生成页里的角色名天然一致。
    同一说话人一换姿势就是另一个 art（…thumpy_1#2$1 / …#11$1），按**目录**聚合，
    因为那对前端就是同一张立绘。
    """
    out: dict[str, dict[str, int]] = {}
    try:
        rows = library.playback_lines(scene_id)
    except Exception:  # noqa: BLE001 —— 章节没镜像 / 坏 JSON 都当「本章无立绘」
        return {}
    for row in rows:
        if row.get("type") not in ("dialogue", "screen"):
            continue
        sprite = _sprite_of_art(row.get("speakerArt"))
        if not sprite:
            continue
        bucket = out.setdefault(_speaker_key(row), {})
        bucket[sprite] = bucket.get(sprite, 0) + 1
    return {k: sorted(v.items(), key=lambda kv: (-kv[1], kv[0])) for k, v in out.items()}


@lru_cache(maxsize=1)
def _sprites_by_char() -> tuple[dict[str, str], dict[str, str]]:
    """(数字段 → 目录, 内部代号 → 目录)。avg_4235_thumpy_1 ↔ char_4235_thumpy。

    立绘目录名里就嵌着干员 id 的数字段，这是 name_map 那条兜底能成立的全部依据。
    """
    by_num: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for d in sorted(_sprite_dirs().values()):
        m = _DIR_ID.match(d)
        if not m:
            continue
        by_num.setdefault(m.group(1), d)
        by_name.setdefault(m.group(2).lower(), d)
    return by_num, by_name


def _sprite_of_char_id(char_id: str) -> str | None:
    m = _CHAR_ID.match((char_id or "").strip().lower())
    if not m:
        return None
    by_num, by_name = _sprites_by_char()
    # 代号优先（「thumpy」比「4235」更抗改号），数字段兜底
    return by_name.get(m.group(2)) or by_num.get(m.group(1))


def _portrait(scene_id: str, speaker: str) -> dict:
    """按「章节 + 说话人」反查立绘；查不到就 sprite=None，前端不出图（不是错误）。"""
    key = (speaker or "").strip()[:120] or library.NARRATION_KEY
    out = {
        "scene": scene_id,
        "speaker": key,
        "scope": "none",       # scene / none（本章没有证据就不猜）
        "via": "none",         # scene / none
        "sprite": None,
        "url": None,
        "thumb": False,
        "w": 0,
        "h": 0,
        "lines": 0,
        "others": [],
        "aliases": [],
    }
    if not _SCENE_ID.match(scene_id or ""):
        raise HTTPException(400, "非法章节 id")
    # 1) 本章：该说话人的台词行用过哪些 speakerArt（取句数最多的那个）
    index = _scene_sprites(scene_id)
    mine = index.get(key) or []
    if mine:
        main, n = mine[0]
        return {
            **out,
            **_portrait_item(main, n),
            "scope": "scene",
            "via": "scene",
            # 同一标签在本章指过别人的话，浮层里可以提示「本章另有 N 个立绘」
            "others": [
                _portrait_item(s, c) for s, c in mine[1:6] if _thumb_url(s)
            ],
            # 本章还有哪些称呼用的是同一张立绘（「塔妮」和「熟悉的声音」同一个人）
            "aliases": [
                k for k, v in index.items()
                if k != key and v and v[0][0] == main
            ][:6],
        }
    # 2) 本章没有证据 → **不猜**。
    #    同名标签跨章节指的人完全可能不同（「？？？」这一章是格拉尼、下一章是斯卡蒂），
    #    按全站最常见立绘去猜只会给出**错的**立绘，比不显示更误导。
    return out


@app.get("/api/thumb/{sprite_id}")
def api_thumb(sprite_id: str):
    """立绘缩略图（pipeline/build_thumbs.py 生成，高 220 webp）。

    sprite_id 只允许 [A-Za-z0-9_$-]，且必须对应 data/assets/characters 下真实存在的
    立绘目录 —— 白名单 + 目录双重校验，路径拼接穿不出去。
    """
    if not _SPRITE_ID.match(sprite_id) or ".." in sprite_id:
        raise HTTPException(400, "非法立绘 id")
    real = _sprite_dirs().get(sprite_id.lower())
    if not real:
        raise HTTPException(404, "没有这个立绘")
    p = _thumb_path(real)
    if not p.is_file():
        raise HTTPException(
            404,
            "缩略图还没生成：跑 python pipeline/build_thumbs.py",
        )
    return FileResponse(
        p,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/portrait/{scene_id}/{speaker:path}")
def api_portrait(scene_id: str, speaker: str):
    """本章说话人 → 立绘。

    返回 {sprite, url, lines, others[], scope, via}；找不到 sprite=None（不是 4xx），
    前端据此不出图。scope: scene=本章有证据 / none=本章没有立绘记录（不猜）。
    """
    return _portrait(scene_id, speaker)



# ---------------------------------------------------------------- 演出页静态资源
# 浏览器模式（uvicorn + 直接打开 web/）下，web/sim/host.html 里的资源根是
#   assetBase: '/asset/assets/'   dataBase: '/data/'
# Electron 有 tstory:// 协议做映射；浏览器没有，所以这里只挂演出真正用到的
# 子目录（**不要**图省事挂整个 data/ —— 那会把 data/audio、data/library 全暴露）。
_SIM_OSS = config.ROOT / "pipeline" / "oss"


def _safe_file(base: Path, rel: str) -> Path | None:
    """把 <rel> 拼到 <base> 下，越界/不存在都返回 None。"""
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel or any(part in ("", ".", "..") for part in rel.split("/")):
        return None
    try:
        root = base.resolve()
        p = (root / rel).resolve()
        p.relative_to(root)
    except (OSError, ValueError):
        return None
    return p if p.is_file() else None


@app.get("/sim/{asset_path:path}")
def sim_static_asset(asset_path: str):
    """web/sim 为主，缺的引擎静态资源回退到 pipeline/oss。

    host.html 要 jquery/preloadjs/toolbox/css（它们只在 pipeline/oss，Electron 的
    tstory://web/sim/ 也是这么回退的）；css 里再引用 fonts/、ui/ 相对路径，
    所以这里用 path 形式一次覆盖，而不是逐个写死文件。
    """
    for base in (config.WEB / "sim", _SIM_OSS):
        p = _safe_file(base, asset_path)
        if p is not None:
            return FileResponse(p)
    raise HTTPException(404, "没有这个演出资源")


@app.get("/asset/assets/characters/{group}/{name}")
@app.get("/asset/assets/avg/characters/{group}/{name}")
def sim_portrait(group: str, name: str, request: Request):
    """只复用本机的立绘文件，不公开其他缓存目录。"""
    rel = f"characters/{group}/{name}"
    if portrait_assets.valid_path(rel):
        path = portrait_assets.find_portrait(rel)
        if path:
            if not path.is_relative_to(config.DATA / "assets"):
                if not request.client or request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
                    raise HTTPException(status_code=403, detail="仅本机可用")
            return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})
    else:
        # 保留旧版目录中的非标准文件名，不能借此探测本地私有目录。
        path = _safe_file(config.DATA / "assets" / "characters", f"{group}/{name}")
        if path:
            return FileResponse(path)
    raise HTTPException(404, "本机还没有这张立绘或表情")


# 首次下载是在后端启动后完成的。提前注册白名单目录，缺文件时由 StaticFiles 返回 404。
class _LibraryFiles(StaticFiles):
    async def check_config(self):
        if Path(self.directory).is_dir():
            await super().check_config()


for _sub, _name in (("assets", "asset"), ("sim", "data-sim"), ("story", "data-story"),
                    ("library/scene", "data-scene")):
    _prefix = "asset" if _sub == "assets" else "data"
    app.mount(f"/{_prefix}/{_sub}", _LibraryFiles(directory=config.DATA / _sub, check_dir=False),
              name=_name)


# ---------------------------------------------------------------- 静态前端
if config.WEB.is_dir():
    app.mount("/", StaticFiles(directory=str(config.WEB), html=True), name="web")


@app.exception_handler(404)
def _nf(_req, exc):  # noqa: ANN001
    return JSONResponse({"error": str(getattr(exc, "detail", "not found"))}, status_code=404)
