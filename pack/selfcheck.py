#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""泰拉故事 便携版 · 自检 —— 双击 `TerraStory.exe --check`（或 check.bat）运行。

检查五件事，最后给一句结论：

  1. 内置 Python 是否真的「自带」（不借用系统 Python）
  2. 依赖是否都能 import
  3. `app.py` 能不能被 uvicorn 载入，能不能真的起来一个后端（/api/health）
  4. 素材完整度（data/ 的七块：剧情库/立绘/音色/演出表/两个索引/缩略图）
  5. 显卡（nvidia-smi / torch.cuda）与 Electron 运行时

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
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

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
    except (OSError, ValueError):
        warn("没有 PACK_INFO.json（调试树或旧包），跳过分片检查")
        return
    parts = int(info.get("parts") or 0)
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
        if v:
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
OPTIONAL = [("torch", "配音（torch）"), ("transformers", "配音（transformers）")]


def check_deps() -> None:
    h("② 依赖")
    for mod, what in DEPS:
        if importlib.util.find_spec(mod) is not None:
            ok(f"{mod:<14} {what}")
        else:
            fail(f"缺 {mod}（{what}）", "包不完整，重新解压全部压缩包")
    has_torch = True
    for mod, what in OPTIONAL:
        if importlib.util.find_spec(mod) is not None:
            ok(f"{mod:<14} {what}")
        else:
            has_torch = False
            warn(f"没有 {mod} —— 阅读/演出/搜索照常用，**配音不可用**")
    if not has_torch:
        print("      （lite 版本来就不含 torch；要配音请换 full 版）")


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
                "desktop/main.js"):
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
BLOCKS = [
    ("剧情库", ["library/catalog.json", "library/scene", "library/media"]),
    ("立绘与音频", ["assets/character.json", "assets/manifest.json",
                    "assets/characters", "assets/background", "assets/images"]),
    ("参考音色", ["voices"]),
    ("演出数据", ["sim/sim-data.json"]),
    ("搜索索引", ["search_index.json.gz", "search_index.meta.json"]),
    ("拼音索引", ["pinyin_index.json.gz", "pinyin_index.meta.json",
                  "voices/name_map.json"]),
    ("立绘缩略图", ["thumbs/index.json"]),
]


def check_data() -> None:
    h("④ 素材（data/）")
    if not DATA.is_dir():
        warn(f"还没有 {DATA}（第一次用请双击 TerraStory.exe 点「开始下载」，或跑 prepare.bat）")
        pending.append("素材还没下载")
        return
    total_b = total_f = 0
    missing = []
    for name, keys in BLOCKS:
        f = b = 0
        miss = [k for k in keys if not (DATA / k).exists()]
        for k in keys:
            ff, bb = dsize(DATA / k)
            f += ff
            b += bb
        total_f += f
        total_b += b
        if miss:
            missing.append((name, miss))
            print(f"  {BAD} {name:<10} 缺 {', '.join(miss)}")
        else:
            extra = ""
            if name == "剧情库":
                extra = f"· {len(list((DATA / 'library' / 'scene').glob('*.json')))} 章"
            elif name == "参考音色":
                extra = f"· {len(list((DATA / 'voices').glob('*.wav')))} 条"
            elif name == "立绘与音频":
                extra = (f"· {len(list((DATA / 'assets' / 'characters').glob('*')))} 组立绘")
            elif name == "立绘缩略图":
                extra = f"· {len(list((DATA / 'thumbs').glob('*.webp')))} 张"
            print(f"  {OK} {name:<10} {human(b):>10}  {f:>6} 个文件 {extra}")
    print(f"  ---- 合计 {human(total_b)} / {total_f} 个文件")
    if missing:
        names = ",".join({"剧情库": "library", "立绘与音频": "assets",
                          "参考音色": "voices", "演出数据": "simdata",
                          "搜索索引": "search_index",
                          "拼音索引": "pinyin_index",
                          "立绘缩略图": "thumbs"}[n] for n, _ in missing)
        pending.append("素材还没下载")
        print()
        print(f"  → 双击 TerraStory.exe 点「开始下载」补齐（或：prepare.bat --only {names}）")
    audio_f, audio_b = dsize(DATA / "audio")
    if audio_f:
        print(f"  另：data/audio {human(audio_b)}（{audio_f} 个已生成配音，属产物）")


# ---------------------------------------------------------------- 5. 硬件
def check_hardware() -> None:
    h("⑤ 显卡与 Electron")
    smi = shutil.which("nvidia-smi") or str(
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe")
    try:
        p = subprocess.run(
            [smi, "--query-gpu=name,memory.total,driver_version",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=15)
        if p.returncode == 0 and (p.stdout or "").strip():
            for line in p.stdout.strip().splitlines():
                ok(f"NVIDIA: {line.strip()}")
        else:
            warn("没检测到 NVIDIA 显卡（没有也能阅读/演出/搜索；配音会很慢或不可用）")
    except (OSError, subprocess.SubprocessError):
        warn("没有 nvidia-smi（没有 NVIDIA 显卡的话不影响阅读）")
    if importlib.util.find_spec("torch") is not None:
        try:
            import torch  # noqa: PLC0415
            if torch.cuda.is_available():
                ok(f"torch.cuda 可用：{torch.cuda.get_device_name(0)} "
                   f"({torch.cuda.get_device_properties(0).total_memory / 1024 ** 3:.1f} GB)")
                ok("torch 的 wheel 自带 CUDA 运行时（不需要装 CUDA Toolkit）；"
                   "用的是系统里较新的 NVIDIA 驱动")
            else:
                warn("torch 装了但 CUDA 不可用（配音会退回 CPU，很慢）")
                print("      → 先更新 NVIDIA 驱动（torch 的 wheel 自带 CUDA 运行时，"
                      "不用装 CUDA Toolkit）")
                print("      → 更新后仍不行，多半是显卡太旧（这个 wheel 是 cu126，需要 Maxwell 之后的型号）")
        except Exception as e:  # noqa: BLE001
            warn(f"import torch 失败：{e!r}")
    if ELECTRON.is_file():
        ok("Electron 运行时在")
    else:
        fail(f"缺 {ELECTRON}", "包不完整，重新解压全部压缩包")
    # 目录可写（首次 import / 生成音频都要写盘）
    try:
        probe = ROOT / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        ok("包目录可写")
    except OSError as e:
        fail(f"包目录不可写（{e}）", "别放在 C:\\Program Files 这类只读位置")


# ---------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    serve = "--no-serve" not in argv
    print("=" * 66)
    print("  泰拉故事 · 便携版自检")
    print("=" * 66)
    print(f"  包根 : {ROOT}")
    print(f"  时间 : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  磁盘 : 可用 {human(shutil.disk_usage(str(ROOT)).free)}")

    check_python()
    check_deps()
    check_app(serve=serve)
    check_data()
    check_hardware()

    print()
    print("=" * 66)
    if fails:
        print(f"  结论：有 {len(fails)} 项没通过（包本身有问题）"
              + (f"，另有 {len(warns)} 条提醒" if warns else ""))
        for f in fails:
            print(f"    {BAD} {f}")
        print("=" * 66)
        return 1
    if pending:
        print("  结论：程序本体正常（Python/依赖/后端/显卡都过了）")
        print(f"       只是素材还没下载 —— 双击 TerraStory.exe 点「开始下载」即可（约 12 GB）。")
        if warns:
            print(f"       另有 {len(warns)} 条提醒，见上面 ⚠️")
        print("=" * 66)
        return 0
    print(f"  结论：全部正常，双击 TerraStory.exe 就开始用"
          + (f"（{len(warns)} 条提醒，见上面 ⚠️）" if warns else ""))
    print("=" * 66)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
