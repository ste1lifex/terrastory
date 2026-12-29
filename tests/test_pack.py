"""产物测试：测「解压后的便携包」，不是源码树。

为什么要有这一类（今晚两次事故）：
  * v0.1.0 包内缺 urllib3（只解压了第一个分片 / 依赖闭包漏了）→ 下载第 2 步崩；
  * v0.1.1 包内 pipeline/oss 为空（build_pack 白名单只带 .py）→ 演出页白屏。
源码树里这些文件一直都在，tests/run_all.py 永远测不出来，所以必须直接打产物。

用法：
    python tests/test_pack.py --tree _pack\\_verify\\terrastory-portable-lite
    python tests/test_pack.py --zip _pack/xxx.zip --work %TEMP%\\ts_pack_test
    python tests/test_pack.py --tree <dir> --only static,api      # 不跑页面
    python tests/test_pack.py --tree <dir> --data <独立测试库>
    python tests/test_pack.py --tree <dir> --keep                 # 保留现场

说明：
  * 默认验证空库的欢迎页和下载管理。显式传 --data DIR 才会临时挂入测试库。
    自带 app/data 的已运行目录可以用 --allow-run-data 验证。使用专用测试数据。
  * 退出即清理：后端进程/端口、临时解压目录、data junction、Chrome 临时目录；
    成功时删 tests/_artifacts/pack/，失败或 --keep 才保留。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ARTIFACTS = HERE / "_artifacts" / "pack"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PACK_REQUIRED_OSS = [
    "jquery.min.js",
    "preloadjs.min.js",
    "krliov.toolbox.js",
    "arknights-scenario.css",
]
PACK_REQUIRED_WEB = [
    "index.html",
    "gen.html",
    "search.html",
    "setup.html",
    "broken.html",
    "sim/host.html",
    "sim/engine-1.js",
    "sim/engine-4.js",
    "sim/sim-voice.js",
    "sim/sim-ui.js",
]
DEPENDENCIES = [
    "requests", "urllib3", "fastapi", "uvicorn", "numpy",
    "soundfile", "pypinyin", "torch", "transformers",
]
FORBIDDEN_AUDIO_EXT = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}

CHECKS: list[dict] = []
_log_lines: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    _log_lines.append(msg)


def check(name: str, fn) -> bool:
    try:
        detail = fn() or ""
        CHECKS.append({"name": name, "ok": True, "detail": str(detail)})
        log(f"[PASS] {name}" + (f"  — {detail}" if detail else ""))
        return True
    except Exception as e:  # noqa: BLE001
        CHECKS.append({"name": name, "ok": False, "detail": str(e)})
        log(f"[FAIL] {name}  — {e}")
        return False


def skip(name: str, reason: str) -> None:
    CHECKS.append({"name": name, "ok": True, "skipped": True, "detail": reason})
    log(f"[SKIP] {name}  — {reason}")


def run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 300,
        env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def port_free(port: int, retries: int = 12) -> bool:
    for _ in range(retries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return True
        time.sleep(0.25)
    return False


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        try:
            p = run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], timeout=20)
        except (OSError, subprocess.SubprocessError):
            return False
        return str(pid) in (p.stdout or "")
    try:
        os.kill(pid, 0)          # POSIX only
    except OSError:
        return False
    return True


def http_json(url: str, timeout: float = 10.0):
    import urllib.request

    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


# ------------------------------------------------------------------ 解压
def resolve_zip_parts(zip_path: Path) -> tuple[list[Path], list[Path]]:
    """返回 (按顺序的已有分片, 缺失分片)。支持 partNofM / 普通 zip。"""
    m = re.match(r"^(?P<prefix>.+)\.part(?P<i>\d+)of(?P<n>\d+)\.zip$", zip_path.name, re.I)
    if not m:
        return [zip_path], []
    n = int(m.group("n"))
    have, missing = [], []
    for i in range(1, n + 1):
        p = zip_path.parent / f"{m.group('prefix')}.part{i}of{n}.zip"
        (have if p.is_file() else missing).append(p)
    return have, missing


def extract_zip(zip_path: Path, work: Path) -> tuple[Path, list[str]]:
    """解压（分片先拼接）到 work/extract；返回 (tree, 缺片说明)。"""
    have, missing = resolve_zip_parts(zip_path)
    notes = []
    if missing:
        notes.append(
            "安装包不完整：缺 " + "、".join(p.name for p in missing) +
            "（只解压部分分片时会缺依赖，如 urllib3/uvicorn）"
        )
    if not have:
        raise RuntimeError(f"没有找到任何分片：{zip_path}")
    extract_dir = work / "extract"
    if extract_dir.exists():
        shutil.rmtree(extract_dir, ignore_errors=True)
    extract_dir.mkdir(parents=True, exist_ok=True)
    if len(have) == 1:
        log(f"  解压 {have[0].name} …")
        with zipfile.ZipFile(have[0]) as zf:
            zf.extractall(extract_dir)
    else:
        # 产品分片方案：每片都是**独立 zip**（各有中央目录），用户把各片解压到
        # 同一目录即可。所以逐片解压合并，不能把字节拼起来再当 zip 读。
        log(f"  逐片解压 {len(have)} 个分片（合并到同一目录）…")
        try:
            for p in have:
                with zipfile.ZipFile(p) as zf:
                    zf.extractall(extract_dir)
        except zipfile.BadZipFile:
            combined = work / "combined.zip"
            log("  分片不是独立 zip，改为字节拼接后解压 …")
            with open(combined, "wb") as out:
                for p in have:
                    with open(p, "rb") as f:
                        shutil.copyfileobj(f, out, 8 * 1024 * 1024)
            with zipfile.ZipFile(combined) as zf:
                zf.extractall(extract_dir)
            combined.unlink(missing_ok=True)
    children = [p for p in extract_dir.iterdir() if p.is_dir()]
    tree = children[0] if len(children) == 1 and not (extract_dir / "app").is_dir() else extract_dir
    return tree, notes


# ------------------------------------------------------------------ data 挂载
def is_junction(path: Path) -> bool:
    try:
        return os.path.isjunction(str(path))  # py3.12+
    except AttributeError:  # pragma: no cover
        return False


def mount_data(tree: Path, data_dir: Path) -> dict:
    """把素材临时挂到 <tree>/app/data；返回恢复信息。"""
    link = tree / "app" / "data"
    backup = None
    before = None
    if os.path.lexists(link):
        before = {
            "junction": is_junction(link),
            "names": sorted(p.name for p in link.iterdir()) if link.is_dir() else [],
        }
        backup = tree / "app" / f".data_backup_{os.getpid()}"
        if os.path.lexists(backup):
            raise RuntimeError(f"备份路径已存在：{backup}")
        os.replace(link, backup)
    try:
        if os.name == "nt":
            p = run(["cmd", "/c", "mklink", "/J", str(link), str(data_dir)], timeout=60)
            if p.returncode != 0:
                raise RuntimeError(f"创建 data junction 失败：{p.stdout} {p.stderr}")
        else:
            os.symlink(data_dir, link, target_is_directory=True)
    except BaseException:
        if backup and not os.path.lexists(link):
            os.replace(backup, link)
        raise
    log(f"  已挂载素材：{link}  ->  {data_dir}")
    return {"link": link, "backup": backup, "before": before}


def unmount_data(info: dict | None) -> dict:
    """卸掉 junction 并恢复原来的 app/data；返回恢复后的状态。"""
    if not info:
        return {}
    link: Path = info["link"]
    try:
        if is_junction(link) or link.is_symlink():
            os.rmdir(link)
    except OSError:
        try:
            os.unlink(link)
        except OSError:
            pass
    backup = info.get("backup")
    if backup and os.path.lexists(backup):
        os.replace(backup, link)
    before = info.get("before")
    if before is None:
        state = {"exists": os.path.lexists(link)}
    else:
        state = {
            "exists": os.path.lexists(link),
            "junction": is_junction(link) if os.path.lexists(link) else False,
            "names": sorted(p.name for p in link.iterdir()) if link.is_dir() else [],
            "expected_names": before["names"],
        }
    return state


def resolve_data_dir(tree: Path, explicit: str | None) -> tuple[Path | None, str]:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if (p / "library" / "catalog.json").is_file():
            return p, "--data 指定"
        raise RuntimeError(f"--data 目录不像素材目录（缺 library/catalog.json）：{p}")
    inside = tree / "app" / "data"
    if (inside / "library" / "catalog.json").is_file():
        return inside, "包内 app/data 已有素材"
    return None, "空库首启（可用 --data 指定独立测试库）"


# ------------------------------------------------------------------ 静态检查
def scan_tree_sizes(tree: Path) -> dict[str, int]:
    out = {"files": 0, "bytes": 0}
    for base, _dirs, names in os.walk(tree):
        for n in names:
            p = Path(base) / n
            try:
                out["bytes"] += p.stat().st_size
                out["files"] += 1
            except OSError:
                pass
    return out


def static_checks(tree: Path, zip_notes: list[str], allow_run_data: bool) -> None:
    app = tree / "app"
    py = tree / "runtime" / "python" / "python.exe"

    def c_structure():
        missing = []
        for rel in ("app/app.py", "app/terrastory/config.py", "runtime/python/python.exe",
                    "app/desktop/main.js", "app/desktop/preload.js"):
            if not (tree / rel).is_file():
                missing.append(rel)
        if missing:
            raise AssertionError("包根缺少：" + "、".join(missing))
        if not (tree / "TerraStory.exe").is_file():
            raise AssertionError("缺少 TerraStory.exe 启动器")
        sz = scan_tree_sizes(tree)
        return f"{sz['files']} 个文件 / {sz['bytes'] / 2**30:.2f} GB"

    def c_python():
        if not py.is_file():
            raise AssertionError(f"没有包内 Python：{py}")
        p = run([str(py), "--version"], timeout=60)
        ver = (p.stdout or p.stderr).strip()
        if p.returncode != 0 or "Python 3." not in ver:
            raise AssertionError(f"内置 Python 跑不起来：{ver[:200]}")
        return ver

    def c_imports():
        if not py.is_file():
            raise AssertionError(f"没有包内 Python：{py}")
        metadata = json.loads((tree / "PACK_INFO.json").read_bytes())
        lite = metadata["edition"] == "lite"
        deps = [m for m in DEPENDENCIES if not lite or m not in ("torch", "transformers")]
        code = "import %s; print('ok')" % ", ".join(deps)
        if lite:
            lock = json.loads((tree / "app/terrastory/engine-glm.json").read_bytes())
            assert lock["engine"] == "glm" and lock["parts"] and all(
                len(p["sha256"]) == 64 and p["bytes"] > 0 for p in lock["parts"])
            code += ("; import importlib.util as u; "
                     "assert not any(u.find_spec(m) for m in ('torch','transformers','torchaudio','scipy'))")
        p = run([str(py), "-c", code], timeout=600)
        if p.returncode != 0:
            tail = "\n".join((p.stderr or p.stdout).strip().splitlines()[-8:])
            raise AssertionError("包内 Python import 失败：\n" + tail)
        return "/".join(deps)

    def c_oss():
        oss = app / "pipeline" / "oss"
        bad = []
        for name in PACK_REQUIRED_OSS:
            p = oss / name
            if not p.is_file():
                bad.append(f"{name}（缺失）")
            elif p.stat().st_size == 0:
                bad.append(f"{name}（0 字节）")
        if bad:
            raise AssertionError("演出引擎资源不全（宿主页会 $ / createjs is not defined）：" + "、".join(bad))
        return "、".join(PACK_REQUIRED_OSS)

    def c_web():
        bad = [name for name in PACK_REQUIRED_WEB if not (app / "web" / name).is_file()]
        if bad:
            raise AssertionError("web 缺文件：" + "、".join(bad))
        return f"{len(PACK_REQUIRED_WEB)} 个关键前端文件"

    def c_no_material():
        hits = []
        data = app / "data"
        if data.exists():
            files = [p for p in data.rglob("*") if p.is_file()]
            if files and not allow_run_data:
                hits.append(f"app/data 带了 {len(files)} 个文件（按发布要求包内不应有 app/data/**；"
                            f"运行过的目录可加 --allow-run-data）")
            elif files:
                log(f"  [注意] app/data 有 {len(files)} 个运行期文件（--allow-run-data 放行）")
        for base, dirs, names in os.walk(tree):
            rel = Path(base).relative_to(tree)
            if rel.parts[:1] == ("runtime",):
                dirs[:] = []
                continue
            for n in names:
                if Path(n).suffix.lower() in FORBIDDEN_AUDIO_EXT:
                    hits.append(str(rel / n))
        if hits:
            raise AssertionError("包里出现不该发布的素材/音频：\n  " + "\n  ".join(hits[:8]))
        return "无 app/data 素材、无非 runtime 音视频"

    if zip_notes:
        CHECKS.append({"name": "安装包完整性（分片齐全）", "ok": False, "detail": "; ".join(zip_notes)})
        log("[FAIL] 安装包完整性（分片齐全）  — " + "; ".join(zip_notes))
    else:
        CHECKS.append({"name": "安装包完整性（分片齐全）", "ok": True, "detail": "分片齐全"})
        log("[PASS] 安装包完整性（分片齐全）  — 分片齐全")
    check("包根结构 / 内置 Python 路径", c_structure)
    check("内置 Python 可运行", c_python)
    check("关键依赖 import（包内 Python）", c_imports)
    check("演出引擎静态资源 pipeline/oss", c_oss)
    check("web 关键页面 / 演出脚本", c_web)
    check("包内不含素材与音视频", c_no_material)


# ------------------------------------------------------------------ 包内后端
class PackBackend:
    def __init__(self, tree: Path, log_path: Path):
        self.tree = tree
        self.python = tree / "runtime" / "python" / "python.exe"
        self.port = free_port()
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self._log = None

    def start(self) -> None:
        app_dir = self.tree / "app"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "wb")
        env = os.environ.copy()
        env.update({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
        cmd = [str(self.python), "-m", "uvicorn", "app:app",
               "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"]
        self.proc = subprocess.Popen(
            cmd, cwd=str(app_dir), env=env,
            stdout=self._log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 180
        last = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"包内后端提前退出（code={self.proc.returncode}）\n{self.tail()}")
            try:
                import urllib.request
                with urllib.request.urlopen(self.base_url + "/api/health", timeout=3) as r:
                    d = json.loads(r.read().decode("utf-8"))
                if d.get("ok"):
                    return
            except Exception as e:  # noqa: BLE001
                last = repr(e)
            time.sleep(0.3)
        raise TimeoutError(f"包内后端 180s 未就绪（{last}）\n{self.tail()}")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    def tail(self, n: int = 40) -> str:
        try:
            return "\n".join(self.log_path.read_text("utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return "(没有日志)"

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        if self._log:
            self._log.close()
            self._log = None


def api_checks(backend: PackBackend, data_mounted: bool) -> None:
    def c_health():
        status, d = http_json(backend.base_url + "/api/health", timeout=30)
        if status != 200 or not d.get("ok"):
            raise AssertionError(f"/api/health {status} {d}")
        return f"scenes={d.get('scenes')} media={d.get('media')} voices={d.get('voices')}"

    def c_setup():
        status, d = http_json(backend.base_url + "/api/setup/status?light=1", timeout=30)
        if status != 200 or not isinstance(d, dict):
            raise AssertionError(f"/api/setup/status {status} {d}")
        if "ready" not in d or "items" not in d:
            raise AssertionError(f"/api/setup/status 字段不对：{list(d)[:10]}")
        return f"ready={d.get('ready')} items={len(d.get('items') or [])}"

    def c_boot():
        status, d = http_json(backend.base_url + "/api/boot", timeout=60)
        if status != 200 or not isinstance(d.get("catalog"), list):
            raise AssertionError(f"/api/boot {status} {str(d)[:200]}")
        return f"catalog={len(d['catalog'])}"

    def c_oss_http():
        import urllib.request
        bad = []
        for name in PACK_REQUIRED_OSS:
            url = backend.base_url + "/sim/" + name
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    body = r.read()
                    if r.status != 200 or not body:
                        bad.append(f"{name}: status={r.status} bytes={len(body)}")
            except Exception as e:  # noqa: BLE001
                bad.append(f"{name}: {e}")
        if bad:
            raise AssertionError("演出静态资源 HTTP 取不到（404 = 包里 oss 缺失）：\n  " + "\n  ".join(bad))
        return "4 个 oss 文件 HTTP 200"

    check("包内后端 /api/health", c_health)
    check("包内后端 /api/setup/status", c_setup)
    check("包内后端 /api/boot", c_boot)
    check("演出静态资源 HTTP 200（/sim/*）", c_oss_http)


def run_ui(backend: PackBackend, artifacts: Path, keep: bool, data_mounted: bool) -> dict:
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        skip("前端页面（真浏览器）", "没有 node")
        return {"ok": True, "skipped": True, "reason": "没有 node"}
    cmd = [node, str(HERE / "test_ui.mjs"), "--base-url", backend.base_url,
           "--artifacts", str(artifacts / "ui")]
    if keep:
        cmd.append("--keep")
    env = os.environ.copy()
    if data_mounted:
        env["TS_PINYIN_INDEX"] = str(backend.tree / "app" / "data" / "pinyin_index.json.gz")
    else:
        env.pop("TS_PINYIN_INDEX", None)
        cmd.append("--empty")
    log("  已有内容与演出回归" if data_mounted else "  空库首启、下载管理")
    p = run(cmd, timeout=900, env=env)
    out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
    log(out)
    m = re.search(r"^##TS_UI_RESULT##(.*)$", out, re.M)
    data = {}
    if m:
        try:
            data = json.loads(m.group(1))
        except ValueError:
            data = {}
    if data.get("skipped"):
        skip("前端页面（真浏览器）", data.get("reason") or "没有浏览器")
        return {"ok": True, "skipped": True, "reason": data.get("reason"), "ui": data}
    ok = bool(data.get("ok")) and p.returncode == 0
    detail = "" if ok else f"test_ui 退出码 {p.returncode}；失败：{data.get('failed')}"
    CHECKS.append({"name": "前端页面（真浏览器）", "ok": ok, "detail": detail, "ui": data})
    log(f"[{'PASS' if ok else 'FAIL'}] 前端页面（真浏览器）" + (f"  — {detail}" if detail else ""))
    return {"ok": ok, "skipped": False, "ui": data, "output": out}


# ------------------------------------------------------------------ 清场 / 报告
def remove_dir(path: Path, retries: int = 8) -> bool:
    for _ in range(retries):
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return True
        except OSError:
            pass
        if not path.exists():
            return True
        time.sleep(0.3)
    try:
        path.rmdir()
    except OSError:
        pass
    return not path.exists()


def main() -> int:
    ap = argparse.ArgumentParser(description="泰拉故事便携包产物测试")
    ap.add_argument("--tree", help="已解压的包目录")
    ap.add_argument("--zip", help="包 zip（分片给 part1ofN 即可，自动拼接）")
    ap.add_argument("--work", help="解压用临时目录（默认系统临时目录，自动清理）")
    ap.add_argument("--empty", action="store_true", help="模拟空库首启，不挂载已有素材目录")
    ap.add_argument("--data", help="显式指定独立测试库，默认仅使用包内已有内容")
    ap.add_argument("--only", default="static,api,ui", help="static,api,ui（逗号分隔）")
    ap.add_argument("--keep", action="store_true", help="保留解压目录/截图/日志/Chrome 临时目录")
    ap.add_argument("--allow-run-data", action="store_true",
                    help="允许 app/data 里有运行期残留文件（测「运行过的目录」时用）")
    args = ap.parse_args()

    if args.empty and args.data:
        ap.error("--empty 与 --data 不能同时使用")
    if bool(args.tree) == bool(args.zip):
        log("需要且只能指定一个：--tree 或 --zip")
        return 2
    selected = [s.strip() for s in args.only.split(",") if s.strip()]
    bad = [s for s in selected if s not in ("static", "api", "ui")]
    if bad:
        log(f"未知套件：{bad}")
        return 2
    selected = [s for s in ("static", "api", "ui") if s in selected]

    if ARTIFACTS.exists() and not args.keep:
        remove_dir(ARTIFACTS)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)

    auto_work = args.work is None
    work = Path(args.work).expanduser().resolve() if args.work else Path(tempfile.mkdtemp(prefix="ts-pack-test-"))
    work.mkdir(parents=True, exist_ok=True)

    log("=" * 78)
    log("  泰拉故事 · 产物测试（测解压后的包，不是源码）")
    log("=" * 78)
    if args.zip:
        log(f"输入   ：{args.zip}")
    else:
        log(f"输入   ：{args.tree}")
    log(f"工作区 ：{work}{'（自动清理）' if auto_work else ''}")
    log(f"套件   ：{', '.join(selected)}")
    log(f"产物   ：{ARTIFACTS}（{'保留' if args.keep else '成功即清理'}）")

    t0 = time.monotonic()
    tree: Path | None = None
    tree_data_before = False
    tree_pyc_before: set[Path] = set()
    backend: PackBackend | None = None
    data_info: dict | None = None
    data_restored: dict = {}
    ui_res: dict = {}
    zip_notes: list[str] = []
    try:
        if args.zip:
            tree, zip_notes = extract_zip(Path(args.zip).expanduser().resolve(), work)
        else:
            tree = Path(args.tree).expanduser().resolve()
        if not (tree / "app" / "app.py").is_file():
            log(f"[FAIL] 输入目录不像便携包（缺 app/app.py）：{tree}")
            return 1
        log(f"包目录 ：{tree}")
        tree_data_before = os.path.lexists(tree / "app" / "data")
        tree_pyc_before = {p for p in (tree / "app").rglob("__pycache__")}

        if "static" in selected:
            log("\n--- 静态完整性")
            static_checks(tree, zip_notes, args.allow_run_data)

        data_dir = None
        data_why = ""
        if any(s in ("api", "ui") for s in selected):
            try:
                data_dir, data_why = (None, "空库验收") if args.empty else resolve_data_dir(tree, args.data)
            except Exception as e:  # noqa: BLE001
                CHECKS.append({"name": "素材解析", "ok": False, "detail": str(e)})
                log(f"[FAIL] 素材解析：{e}")
                return 1

        if "api" in selected or "ui" in selected:
            log("\n--- 包内后端 / API")
            if not (tree / "runtime" / "python" / "python.exe").is_file():
                check("包内后端 /api/health", lambda: (_ for _ in ()).throw(AssertionError("包内 Python 不存在")))
            else:
                if data_dir is not None and data_dir != tree / "app" / "data":
                    try:
                        data_info = mount_data(tree, data_dir)
                    except Exception as e:  # noqa: BLE001
                        CHECKS.append({"name": "挂载素材", "ok": False, "detail": str(e)})
                        log(f"[FAIL] 挂载素材失败：{e}")
                        return 1
                elif data_dir is not None:
                    log(f"  素材：{data_dir}（{data_why}）")
                else:
                    log(f"  [注意] 没有素材可挂载：{data_why}（验证空库入口）")
                backend = PackBackend(tree, ARTIFACTS / "server.log")
                try:
                    backend.start()
                    log(f"  包内后端：{backend.base_url}（pid {backend.pid}）")
                    if "api" in selected:
                        api_checks(backend, data_dir is not None)
                except Exception as e:  # noqa: BLE001
                    CHECKS.append({"name": "包内后端启动", "ok": False, "detail": str(e)})
                    log(f"[FAIL] 包内后端启动  — {e}")

        if "ui" in selected:
            log("\n--- 前端页面（真浏览器）")
            if backend is None:
                skip("前端页面（真浏览器）", "后端没起来")
            else:
                ui_res = run_ui(backend, ARTIFACTS, args.keep, data_dir is not None)
    finally:
        if backend is not None:
            backend.stop()
        if data_info is not None:
            data_restored = unmount_data(data_info)
        # 没挂素材时，包内后端首次启动会自己生成 app/data/pinyin_index.*；
        # 如果这个目录本来就是干净的，测完删掉，别污染输入目录。
        if data_info is None and not tree_data_before and os.path.lexists(tree / "app" / "data"):
            remove_dir(tree / "app" / "data")
        # 包内 Python 启动会新增 __pycache__；只删本轮新产生的，别动包里原有的
        for pyc in set((tree / "app").rglob("__pycache__")) - tree_pyc_before:
            remove_dir(pyc)
        # 跑 test_pack 本身在 tests/ 下产生的字节码也清掉
        remove_dir(HERE / "__pycache__")
        # 解压目录 / 临时文件
        if auto_work or not args.keep:
            remove_dir(work)

    # 汇总
    failed = [c for c in CHECKS if not c["ok"]]
    skipped = [c for c in CHECKS if c.get("skipped")]
    ok = not failed
    log("\n" + "=" * 78)
    log("  汇总")
    log("=" * 78)
    log(f"  {len(CHECKS) - len(failed) - len(skipped)}/{len(CHECKS) - len(skipped)} 通过"
        + (f" · {len(skipped)} 跳过" if skipped else "")
        + (f" · {len(failed)} 失败" if failed else ""))
    if failed:
        for c in failed:
            log(f"  - {c['name']}: {c['detail'].splitlines()[0] if c['detail'] else ''}")
    log(f"总耗时 {time.monotonic() - t0:.1f}s")

    # 残留检查
    issues = []
    log("\n--- 残留检查")
    if backend is not None:
        if pid_alive(backend.pid) or not port_free(backend.port):
            issues.append(f"后端残留 pid={backend.pid} port={backend.port}")
            log(f"[FAIL] 后端残留 pid={backend.pid} port={backend.port}")
        else:
            log(f"[通过] 后端进程已退出、端口 {backend.port} 已释放")
    if data_info is not None:
        link = data_info["link"]
        bad = False
        if data_info.get("before") is None:
            if os.path.lexists(link):
                bad = True
        else:
            if not os.path.lexists(link) or is_junction(link):
                bad = True
            elif sorted(p.name for p in link.iterdir()) != data_info["before"]["names"]:
                bad = True
        if bad:
            issues.append(f"data 挂载未恢复：{link}")
            log(f"[FAIL] data 挂载未恢复：{link}（{data_restored}）")
        else:
            log("[通过] data 挂载已卸载、原 app/data 已恢复")
    if auto_work and work.exists() and not args.keep:
        issues.append(f"解压临时目录未清理：{work}")
        log(f"[FAIL] 解压临时目录未清理：{work}")
    elif auto_work:
        log(f"[通过] 解压临时目录已清理")
    ui = ui_res.get("ui") or {}
    if ui and not ui.get("skipped"):
        if args.keep:
            log(f"[保留] Chrome 临时目录：{ui.get('chromeProfile')}")
        elif ui.get("profileCleaned") and not (ui.get("chromeProfile") and Path(ui["chromeProfile"]).exists()):
            log("[通过] Chrome 临时目录已删除")
        else:
            issues.append(f"Chrome 残留：{ui.get('chromeProfile')}")
            log(f"[FAIL] Chrome 残留：{ui.get('chromeProfile')}")

    if not args.keep and ok and not issues:
        remove_dir(ARTIFACTS)
        if ARTIFACTS.exists():
            issues.append(f"_artifacts/pack 未清理：{ARTIFACTS}")
            log(f"[FAIL] _artifacts/pack 未清理：{ARTIFACTS}")
        else:
            log("[通过] tests/_artifacts/pack 已清理")
    elif args.keep:
        log(f"[保留] 产物目录：{ARTIFACTS}（--keep）")
    elif not ok:
        log(f"[保留] 失败现场：{ARTIFACTS}")
        (ARTIFACTS / "result.json").write_text(
            json.dumps({"ok": ok, "checks": CHECKS, "ui": ui_res, "zip_notes": zip_notes},
                       ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    if issues:
        ok = False
    log("")
    log("结果：" + ("全部通过 ✅" if ok else "有失败 ❌"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
