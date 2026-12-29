#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""泰拉故事 便携版 · 自检 —— 双击 `TerraStory.exe --check`（或 check.bat）运行。

检查安装包、内置 Python、应用依赖、后端、按需内容和写入权限。
独立配音环境只读本地文件标记。不会加载推理库或调用显卡。

任何一项失败都会打印「怎么修」，不会甩 traceback。
退出码 0 = 可以用；1 = 有问题。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent      # 包根
APP = ROOT / "app"
PY = ROOT / "runtime" / "python" / "python.exe"
ELECTRON = ROOT / "runtime" / "electron" / "electron.exe"
DATA = APP / "data"

OK = "✅"
BAD = "❌"
WARN = "⚠️ "
fails: list[str] = []       # 包本体坏了（必须修）
pending: list[str] = []     # 素材没下载（跑首次准备即可，不算坏）
warns: list[str] = []


def h(title: str) -> None:
    print()
    print(title)
    print("-" * 66)


def human(n: float) -> str:
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} B" if u == "B" else f"{n:.2f} {u}"
        n /= 1024
    return f"{n:.2f} TB"


def dsize(p: Path) -> tuple[int, int]:
    f = b = 0
    if p.is_file():
        return 1, p.stat().st_size
    for base, _d, names in os.walk(p):
        for n in names:
            try:
                b += os.path.getsize(os.path.join(base, n))
                f += 1
            except OSError:
                pass
    return f, b


def fail(msg: str, fix: str = "") -> None:
    fails.append(msg)
    print(f"  {BAD} {msg}")
    if fix:
        print(f"      → {fix}")


def warn(msg: str) -> None:
    warns.append(msg)
    print(f"  {WARN} {msg}")


def ok(msg: str) -> None:
    print(f"  {OK} {msg}")


# ---------------------------------------------------------------- 1. Python
def check_pack_parts() -> None:
    """分片完整性：只有最后一片带 PART2.ok，PACK_INFO.json 写明一共几片。

    2025-12 的事故：用户只解压了 part1，目录结构看着是全的，跑到下载/启动才报
    `No module named urllib3` / `uvicorn`。这里在自检最前面就明确点出来。
    """
    h("⓪ 安装包完整性（分片）")
    info = {}
    try:
        info = json.loads((ROOT / "PACK_INFO.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        warn("没有 PACK_INFO.json（调试树或旧包），跳过分片检查")
        return
    except (OSError, ValueError):
        fail("无法读取安装包清单", "将完整压缩包解压到新目录")
        return
    parts = info.get("parts", 0) if isinstance(info, dict) else None
    if type(parts) is not int or parts < 0:
        fail("安装包清单中的分片数无效", "将完整压缩包解压到新目录")
        return
    idx = info.get("part_index")
    ver = info.get("version") or "?"
    if parts <= 1:
        ok(f"单文件包（v{ver}），不需要分片")
        return
    if (ROOT / "PART2.ok").is_file():
        ok(f"分片齐全：共 {parts} 片，现在是第 {idx} 片解压后（v{ver}）")
        return
    fail(f"安装包不完整：只解压了第 1 片（本版共 {parts} 片）",
         "把其余分片也解压到同一个目录（会合并），解压完包根应有 PART2.ok")


def check_python() -> None:
    h("① 内置 Python")
    print(f"  可执行文件 : {sys.executable}")
    print(f"  sys.prefix : {sys.prefix}")
    print(f"  版本       : {sys.version.split()[0]} ({sys.platform})")
    if not PY.is_file():
        fail(f"缺 {PY}", "压缩包分片要全部解压到同一个目录")
        return
    try:
        inside = Path(sys.executable).resolve() == PY.resolve()
    except OSError:
        inside = False
    if inside:
        ok("用的是包内解释器")
    else:
        fail(f"当前解释器不是包内的：{sys.executable}",
             f"双击 TerraStory.exe --check（它会用 {PY}）")
    # 隔离性：PATH 里不该有 python 也能跑；sys.path 不该出现系统 site-packages
    which = shutil.which("python") or shutil.which("python3")
    print(f"  PATH 里的 python : {which or '（无）'}")
    leaked = [p for p in sys.path
              if p and str(Path(p).resolve()).lower()
              not in (str(Path(sys.prefix).resolve()).lower(),
                      str(Path(sys.executable).parent.resolve()).lower(),
                      str((ROOT / 'app').resolve()).lower())
              and "site-packages" in p.lower()
              and not str(Path(p).resolve()).lower().startswith(
                  str(ROOT.resolve()).lower())]
    if leaked:
        warn(f"sys.path 里有包外的 site-packages：{leaked[:2]}")
    else:
        ok("没有借用包外的 site-packages")
    # 环境变量残留
    for k in ("PYTHONHOME", "PYTHONPATH"):
        v = (os.environ.get(k) or "").strip()
        if v and not (k == "PYTHONPATH" and os.path.normcase(v) == os.path.normcase(str(APP))):
            warn(f"环境里带着 {k}={v}（可能影响其它程序，但不影响本包）")


# ---------------------------------------------------------------- 2. 依赖
DEPS = [
    ("fastapi", "后端框架"),
    ("uvicorn", "后端服务器"),
    ("PIL", "缩略图（Pillow）"),
    ("numpy", "音频/统计"),
    ("requests", "素材下载"),
    ("pypinyin", "拼音搜索"),
    ("soundfile", "音频读写"),
]


def check_deps() -> None:
    h("② 依赖")
    for mod, what in DEPS:
        if importlib.util.find_spec(mod) is not None:
            ok(f"{mod:<14} {what}")
        else:
            fail(f"缺 {mod}（{what}）", "包不完整，重新解压全部压缩包")
    try:
        from terrastory import engines
        engine = engines.ACTIVE
        if engine.installed():
            ok(f"检测到独立的 {engine.title} 配音环境")
        elif engine.python():
            ok(f"检测到兼容的 {engine.title} 配音环境")
        else:
            print("  未安装配音环境。阅读、演出和搜索均可使用。")
            return
        if engine.model.ready():
            ok("配音模型文件已就绪（未运行推理）")
        else:
            print("  配音模型尚未就绪，可在下载管理中按需安装。")
    except (ImportError, OSError, ValueError) as exc:
        warn(f"无法核对可选配音组件（{exc}）")


# ---------------------------------------------------------------- 3. 后端
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http_json(url: str, timeout: float = 2.0) -> dict | None:
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def check_app(serve: bool = True) -> None:
    h("③ 后端（app.py）")
    if not (APP / "app.py").is_file():
        fail(f"缺 {APP / 'app.py'}", "包不完整，重新解压全部压缩包")
        return
    for rel in ("web/index.html", "terrastory/config.py", "pipeline/bootstrap.py",
                "desktop/main.js", "desktop/library-index.js", "desktop/portrait-assets.js", "terrastory/portrait_assets.py",
                "web/welcome.html", "web/sim/host.html", "web/sim/sim-faces.js"):
        if not (APP / rel).is_file():
            fail(f"缺 app/{rel}", "包不完整，重新解压全部压缩包")
    # 只 import 不跑服务
    code = ("import uvicorn;"
            "m = uvicorn.importer.import_from_string('app:app');"
            "print('OK', type(m).__name__)")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(APP)
    env["PYTHONIOENCODING"] = "utf-8"
    t0 = time.time()
    p = subprocess.run([sys.executable, "-c", code], cwd=str(APP), env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180)
    if p.returncode == 0 and "OK FastAPI" in (p.stdout or ""):
        ok(f"uvicorn 能载入 app:app（{time.time() - t0:.1f}s）")
    else:
        tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-6:]
        fail("uvicorn 载入 app:app 失败", "把下面几行发出来：")
        for line in tail:
            print("      " + line)
        return
    if not serve:
        return
    # 真起一个后端，探一次 /api/health（和用户双击启动时做的事一样）
    port = free_port()
    env2 = dict(env)
    log = APP / "logs"
    log.mkdir(parents=True, exist_ok=True)
    logf = log / "selfcheck-backend.log"
    t0 = time.time()
    with open(logf, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "uvicorn", "app:app",
             "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(APP), env=env2, stdout=fh, stderr=subprocess.STDOUT)
        data = None
        try:
            for _ in range(120):
                if proc.poll() is not None:
                    break
                data = http_json(f"http://127.0.0.1:{port}/api/health")
                if data:
                    break
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
    if data and data.get("ok"):
        ok(f"后端起来了，/api/health 正常（{time.time() - t0:.1f}s，端口 {port}）")
        print(f"      scenes={data.get('scenes')}  media={data.get('media')}  "
              f"voices={data.get('voices')}  thumbs={data.get('thumbs')}  "
              f"glmExists={data.get('glmExists')}")
        if data.get("glm"):
            print(f"      配音解释器 : {data['glm']}")
    else:
        fail("后端没起来（/api/health 无响应）", f"看日志：{logf}")
        try:
            lines = logf.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines[-8:]:
                print("      " + line)
        except OSError:
            pass


# ---------------------------------------------------------------- 4. 素材
def check_data() -> None:
    """按需下载没有统一的全库完成门槛。这里只检查入口，不递归扫描数万张图片。"""
    h("④ 本机内容")
    catalog = DATA / "library/catalog.json"
    if not catalog.is_file():
        pending.append("尚未获取目录")
        print("  尚未获取剧情目录。请在欢迎页获取目录。")
    else:
        try:
            rows = json.loads(catalog.read_bytes())
            if not isinstance(rows, list) or not any(isinstance(r, dict) and r.get("id") for r in rows):
                raise ValueError
            ok(f"目录共 {len(rows)} 条")
        except (OSError, ValueError, RecursionError):
            warn("无法读取剧情目录。请在下载管理中重新获取目录，已保存的作品会保留。")
    count = sum(1 for f in (DATA / "library/scene").glob("*.json") if f.is_file())
    print(f"  已保存正文 {count} 章。可在故事详情按章下载正文或演出。")
    if (DATA / "sim/sim-data.json").is_file():
        ok("演出索引已生成，可在章节详情检查所需立绘和表情")
    else:
        print("  尚未生成演出索引，下载章节演出时会自动生成。")
    if not (DATA / "search_index.json.gz").is_file():
        print("  正文搜索索引未就绪。下载正文后会按需建立。")


def check_desktop() -> None:
    h("⑤ 桌面端与安装目录")
    if ELECTRON.is_file():
        ok("Electron 运行时已就绪")
    else:
        fail(f"缺 {ELECTRON}", "请重新解压完整安装包")
    try:
        # 不能覆盖用户已有的固定文件名，包括过去检查时使用的 .write_probe。
        with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".ts_check_"):
            pass
        ok("安装目录可写")
    except OSError as e:
        fail(f"安装目录不可写（{e}）", "请解压到有写入权限的文件夹")


# ---------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    fails.clear()
    pending.clear()
    warns.clear()
    serve = "--no-serve" not in argv
    print("=" * 66)
    print("  泰拉故事 · 便携版自检")
    print("=" * 66)
    print(f"  包根 : {ROOT}")
    print(f"  时间 : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  磁盘 : 可用 {human(shutil.disk_usage(str(ROOT)).free)}")

    check_pack_parts()
    check_python()
    check_deps()
    check_app(serve=serve)
    check_data()
    check_desktop()

    print()
    print("=" * 66)
    if fails:
        print(f"  结论：有 {len(fails)} 项没通过（包本身有问题）"
              + (f"，另有 {len(warns)} 条提醒" if warns else ""))
        for f in fails:
            print(f"    {BAD} {f}")
        print("=" * 66)
        return 1
    print("  结论：程序本体检查通过，可启动 TerraStory.exe。")
    if pending:
        print("  初次使用可先获取目录，之后按章下载。")
    if warns:
        print(f"  另有 {len(warns)} 条提醒，请查看上文。")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
