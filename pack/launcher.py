#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""泰拉故事 · 便携版启动器（TerraStory.exe）

职责只有三件事：**起后端 → 起 Electron → 退出时收尾**。
不弹任何「交互式」窗口（没有首启下载对话框、没有下载进度窗）——
素材 / 模型下载、首启向导、安装包不完整提示全部在应用界面里
（`web/setup.html` / `web/broken.html`）。

命令行开关（排障用，都不开 GUI 对话框）：

    TerraStory.exe              启动（双击即可）
    TerraStory.exe --prepare   只跑首次准备（控制台流式输出 pipeline.bootstrap）
    TerraStory.exe --check     只自检，控制台输出后退出
    TerraStory.exe --stop      停止本目录起的进程
    TerraStory.exe --version   版本（启动器 + 应用版本 + 分片信息）
    TerraStory.exe --probe --json <path>   构建期探针（写 JSON 后退出）

包健康结果（分片完整性 / 缺依赖 / 布局问题）不再弹窗，而是：

  * 写 `app/data/.pack-health.json`；
  * 通过环境变量传给后端与 Electron：
    `TS_APP_VERSION`、`TS_PACK_PARTS`、`TS_PACK_PART_INDEX`、
    `TS_PACK_COMPLETE`、`TS_DEPS_MISSING`、`TS_PACK_PROBLEMS`（有才给）。

其它约定：
  * 干净进程环境：剥掉 ELECTRON_RUN_AS_NODE / NODE_OPTIONS / PYTHONHOME /
    PYTHONPATH，显式设 TS_PYTHON / TS_PORTABLE / PYTHONPATH。
  * 单实例：具名互斥量 + 枚举本目录窗口，第二份只把已有窗口提到前台。
  * 不残留：uvicorn 与 electron 塞进同一个 Job Object（KILL_ON_JOB_CLOSE），
    启动器退出（正常/崩溃/被 --stop 杀）整棵树自动带走。
  * 只用 stdlib + ctypes；唯一会弹的系统提示是「连 Electron 都缺」这种
    根本无法进入界面的极端情况。

退出码：0 正常；1 启动失败；2 包不完整；3 已有实例在运行。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

VERSION = "1.0.0"
APP_TITLE = "泰拉故事"

# ───────────────────────────── 路径 ─────────────────────────────
# onefile 会解压到 %TEMP%，但 sys.executable 仍是包根里的 TerraStory.exe（可靠）；
# `__file__` 落在临时解压目录，不能用来定位包根。
FROZEN = bool(getattr(sys, "frozen", False))


def _root() -> Path:
    env = os.environ.get("TERRASTORY_ROOT")
    # 构建探针可能从临时目录运行副本。正常便携版绝不能被旧环境变量指去别的安装。
    if env and (not FROZEN or sys.argv[1:2] == ["--probe"]):
        return Path(env).resolve()
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent      # pack/launcher.py → 仓库根


ROOT = _root()
PY = ROOT / "runtime" / "python" / "python.exe"
ELECTRON = ROOT / "runtime" / "electron" / "electron.exe"
APP = ROOT / "app"
DESKTOP = APP / "desktop"
README = ROOT / "README.txt"
SELFCHECK = ROOT / "tools" / "selfcheck.py"
LOG_DIR = APP / "logs"
LOG_PATH = LOG_DIR / "launcher.log"
BACKEND_LOG = LOG_DIR / "launcher-backend.log"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NEW_PROCESS_GROUP = 0x00000200

BACKEND_HEALTH_TIMEOUT = float(os.environ.get("TS_LAUNCHER_TIMEOUT", "120"))

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

# ─────────────── Win32 原型（不声明的话 64 位句柄会被截断成 int） ───────────────
DWORD = wintypes.DWORD
BOOL = wintypes.BOOL
HANDLE = wintypes.HANDLE
HWND = wintypes.HWND
UINT = wintypes.UINT
WPARAM = wintypes.WPARAM
LPARAM = wintypes.LPARAM
LRESULT = ctypes.c_ssize_t
UINT_PTR = ctypes.c_size_t
HINSTANCE = wintypes.HINSTANCE
HMENU = wintypes.HMENU


def _proto(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


_GetStdHandle = _proto(_k32, "GetStdHandle", HANDLE, DWORD)
_GetFileType = _proto(_k32, "GetFileType", DWORD, HANDLE)
_AttachConsole = _proto(_k32, "AttachConsole", BOOL, DWORD)
_AllocConsole = _proto(_k32, "AllocConsole", BOOL)
_GetConsoleWindow = _proto(_k32, "GetConsoleWindow", HWND)
_CreateMutexW = _proto(_k32, "CreateMutexW", HANDLE, ctypes.c_void_p, BOOL,
                       wintypes.LPCWSTR)
_CloseHandle = _proto(_k32, "CloseHandle", BOOL, HANDLE)
_OpenProcess = _proto(_k32, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
_QueryFullProcessImageNameW = _proto(_k32, "QueryFullProcessImageNameW", BOOL,
                                     HANDLE, DWORD, wintypes.LPWSTR,
                                     ctypes.POINTER(DWORD))
_CreateToolhelp32Snapshot = _proto(_k32, "CreateToolhelp32Snapshot", HANDLE,
                                   DWORD, DWORD)
_Process32FirstW = _proto(_k32, "Process32FirstW", BOOL, HANDLE, ctypes.c_void_p)
_Process32NextW = _proto(_k32, "Process32NextW", BOOL, HANDLE, ctypes.c_void_p)
_TerminateProcess = _proto(_k32, "TerminateProcess", BOOL, HANDLE, UINT)
_WaitForSingleObject = _proto(_k32, "WaitForSingleObject", DWORD, HANDLE, DWORD)
_CreateJobObjectW = _proto(_k32, "CreateJobObjectW", HANDLE, ctypes.c_void_p,
                           wintypes.LPCWSTR)
_SetInformationJobObject = _proto(_k32, "SetInformationJobObject", BOOL, HANDLE,
                                  ctypes.c_int, ctypes.c_void_p, DWORD)
_AssignProcessToJobObject = _proto(_k32, "AssignProcessToJobObject", BOOL, HANDLE,
                                   HANDLE)
_TerminateJobObject = _proto(_k32, "TerminateJobObject", BOOL, HANDLE, UINT)
_GetModuleHandleW = _proto(_k32, "GetModuleHandleW", HINSTANCE, wintypes.LPCWSTR)

_RegisterClassW = _proto(_user32, "RegisterClassW", ctypes.c_ushort,
                         ctypes.c_void_p)
_CreateWindowExW = _proto(_user32, "CreateWindowExW", HWND, DWORD,
                          wintypes.LPCWSTR, wintypes.LPCWSTR, DWORD,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, HWND, HMENU, HINSTANCE, ctypes.c_void_p)
_DefWindowProcW = _proto(_user32, "DefWindowProcW", LRESULT, HWND, UINT,
                         WPARAM, LPARAM)
_DestroyWindow = _proto(_user32, "DestroyWindow", BOOL, HWND)
_ShowWindow = _proto(_user32, "ShowWindow", BOOL, HWND, ctypes.c_int)
_UpdateWindow = _proto(_user32, "UpdateWindow", BOOL, HWND)
_SetForegroundWindow = _proto(_user32, "SetForegroundWindow", BOOL, HWND)
_SetWindowTextW = _proto(_user32, "SetWindowTextW", BOOL, HWND,
                         wintypes.LPCWSTR)
_SendMessageW = _proto(_user32, "SendMessageW", LRESULT, HWND, UINT, WPARAM,
                       LPARAM)
_PostMessageW = _proto(_user32, "PostMessageW", BOOL, HWND, UINT, WPARAM, LPARAM)
_PostQuitMessage = _proto(_user32, "PostQuitMessage", None, ctypes.c_int)
_GetMessageW = _proto(_user32, "GetMessageW", ctypes.c_int,
                      ctypes.POINTER(wintypes.MSG), HWND, UINT, UINT)
_TranslateMessage = _proto(_user32, "TranslateMessage", BOOL,
                           ctypes.POINTER(wintypes.MSG))
_DispatchMessageW = _proto(_user32, "DispatchMessageW", LRESULT,
                           ctypes.POINTER(wintypes.MSG))
_SetTimer = _proto(_user32, "SetTimer", UINT_PTR, HWND, UINT_PTR, UINT,
                   ctypes.c_void_p)
_KillTimer = _proto(_user32, "KillTimer", BOOL, HWND, UINT_PTR)
_MessageBoxW = _proto(_user32, "MessageBoxW", ctypes.c_int, HWND,
                      wintypes.LPCWSTR, wintypes.LPCWSTR, UINT)
_EnumWindows = _proto(_user32, "EnumWindows", BOOL, ctypes.c_void_p, LPARAM)
_EnumWindows.argtypes = [ctypes.c_void_p, LPARAM]
_IsWindowVisible = _proto(_user32, "IsWindowVisible", BOOL, HWND)
_GetWindowThreadProcessId = _proto(_user32, "GetWindowThreadProcessId", DWORD,
                                   HWND, ctypes.POINTER(DWORD))
_GetWindowTextLengthW = _proto(_user32, "GetWindowTextLengthW", ctypes.c_int,
                               HWND)
_GetWindowTextW = _proto(_user32, "GetWindowTextW", ctypes.c_int, HWND,
                         wintypes.LPWSTR, ctypes.c_int)
# 光标和图标都通过整数资源编号加载。
_LoadCursorW = _proto(_user32, "LoadCursorW", HANDLE, HINSTANCE,
                      ctypes.c_void_p)
_LoadIconW = _proto(_user32, "LoadIconW", HANDLE, HINSTANCE, ctypes.c_void_p)
_GetDC = _proto(_user32, "GetDC", HANDLE, HWND)
_ReleaseDC = _proto(_user32, "ReleaseDC", ctypes.c_int, HWND, HANDLE)
_AdjustWindowRectEx = _proto(_user32, "AdjustWindowRectEx", BOOL,
                             ctypes.POINTER(wintypes.RECT), DWORD, BOOL, DWORD)
_GetSystemMetrics = _proto(_user32, "GetSystemMetrics", ctypes.c_int,
                           ctypes.c_int)

_CreateFontW = _proto(_gdi32, "CreateFontW", HANDLE,
                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, DWORD, DWORD, DWORD, DWORD, DWORD, DWORD,
                      DWORD, DWORD, wintypes.LPCWSTR)
_GetDeviceCaps = _proto(_gdi32, "GetDeviceCaps", ctypes.c_int, HANDLE,
                        ctypes.c_int)

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
_EnumWindows.argtypes = [WNDENUMPROC, LPARAM]

# ───────────────────────────── 小工具 ─────────────────────────────
def log(msg: str) -> None:
    """写 app/logs/launcher.log（目录不可写就安静跳过）。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write("%s [%d] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                       os.getpid(), msg))
    except OSError:
        pass


def human(n: float) -> str:
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


PART2_MARKER = ROOT / "PART2.ok"
PACK_INFO = ROOT / "PACK_INFO.json"
VERSION_FILE = ROOT / "VERSION"


def app_version() -> str:
    """「泰拉故事」版本号：包根 VERSION 文件（构建时由 build_pack 写入）。"""
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def pack_info() -> dict:
    try:
        info = json.loads(PACK_INFO.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or type(info.get("parts", 0)) is not int or info.get("parts", 0) < 0:
            return {"parts": 0, "invalid": True}
        return info
    except (OSError, ValueError):
        return {}


def pack_completeness_problem() -> str:
    """分片没解全时返回一句给用户看的话（空串 = 没问题）。

    原理：每个分片都带 PACK_INFO.json（写明一共几片），**只有最后一片**带
    PART2.ok。只解第 1 片时 PACK_INFO 说 parts=2、却没有 PART2.ok —— 于是
    能给出明确提示，而不是让用户看到 `No module named uvicorn`。
    """
    info = pack_info()
    if info.get("invalid"):
        return "安装包清单格式错误，请重新解压到新目录，并保留原有数据。"
    if not info:
        log("没有 PACK_INFO.json（调试树或旧包），跳过分片完整性检查")
        return ""
    parts = int(info.get("parts") or 0)
    if parts > 1 and not PART2_MARKER.is_file():
        return (
            f"安装包不完整：只解压了第 1 片（本版共 {parts} 片）。\n\n"
            "请把 part1of2.zip 和 part2of2.zip **都解压到同一个目录**"
            "（提示合并/覆盖时选「是」），然后重新运行。\n\n"
            "解压完包根应该能看到 PART2.ok。\n"
            "参考 README.txt 的「两个分片都要解压到同一个目录」。"
        )
    return ""


def check_runtime_deps() -> list[str]:
    """起后端之前用包内 python 快速 import 一遍；返回缺失的模块名。

    没有这一步时，缺 uvicorn/urllib3 会表现成「后端进程已退出（返回码 1）」，
    用户完全不知道是没解压第 2 片。
    """
    if not PY.is_file():
        return []
    mods = ["uvicorn", "fastapi", "numpy", "soundfile", "pypinyin",
            "requests", "urllib3"]
    code = (
        "import importlib\n"
        "mods = %r\n"
        "bad = []\n"
        "for m in mods:\n"
        "    try:\n"
        "        importlib.import_module(m)\n"
        "    except Exception:\n"
        "        bad.append(m)\n"
        "print('MISSING=' + ','.join(bad))\n"
    ) % (mods,)
    try:
        p = subprocess.run([str(PY), "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180,
                           creationflags=CREATE_NO_WINDOW, cwd=str(ROOT))
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"依赖预检跑不起来（忽略）：{exc!r}")
        return []
    for line in (p.stdout or "").splitlines():
        if line.startswith("MISSING="):
            return [m for m in line.split("=", 1)[1].split(",") if m]
    log(f"依赖预检输出异常，忽略：{((p.stdout or '') + (p.stderr or ''))[-300:]}")
    return []


# ───────────────────────────── 包健康快照 ─────────────────────────────
# 启动器不再弹任何「交互」对话框：分片不全 / 依赖缺失 / 布局问题，
# 一律写进 app/data/.pack-health.json + 环境变量，由 Electron 里的
# setup / broken 页显示（启动器只负责起进程）。
PACK_HEALTH = APP / "data" / ".pack-health.json"


def collect_pack_health() -> dict:
    """一次性体检：版本 / 分片完整性 / 依赖 / 布局。"""
    info = pack_info()
    parts = int(info.get("parts") or 0)
    return {
        "app": "泰拉故事",
        "version": app_version(),
        "parts": parts,
        "part_index": int(info.get("part_index") or 0),
        "part_ok": parts <= 1 or PART2_MARKER.is_file(),
        "deps_missing": check_runtime_deps(),
        "layout_problems": layout_problems(),
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def write_pack_health(health: dict) -> Path | None:
    try:
        PACK_HEALTH.parent.mkdir(parents=True, exist_ok=True)
        PACK_HEALTH.write_text(
            json.dumps(health, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8", newline="\n")
        return PACK_HEALTH
    except OSError as exc:
        log(f"写 {PACK_HEALTH} 失败（继续）：{exc!r}")
        return None


def health_env(health: dict) -> dict:
    """同样的信息给子进程（后端 / Electron / 页面都能读到）。"""
    out = {
        "TS_APP_VERSION": health.get("version") or "",
        "TS_PACK_PARTS": str(health.get("parts") or 0),
        "TS_PACK_PART_INDEX": str(health.get("part_index") or 0),
        "TS_PACK_COMPLETE": "1" if health.get("part_ok") else "0",
    }
    missing = health.get("deps_missing") or []
    if missing:
        out["TS_DEPS_MISSING"] = ",".join(missing)
    problems = health.get("layout_problems") or []
    if problems:
        out["TS_PACK_PROBLEMS"] = " | ".join(problems)
    return out


def layout_problems() -> list[str]:
    """包本体是否齐全（分片没解压全会缺文件）。"""
    problems = []
    if not PY.is_file():
        problems.append(f"缺 {PY.relative_to(ROOT)}（包内 Python）")
    if not ELECTRON.is_file():
        problems.append(f"缺 {ELECTRON.relative_to(ROOT)}（Electron 运行时）")
    if not (APP / "app.py").is_file():
        problems.append(f"缺 app\\app.py")
    if not (DESKTOP / "main.js").is_file():
        problems.append("缺 app\\desktop\\main.js")
    if FROZEN and not (ROOT / "_internal").is_dir():
        problems.append("缺 _internal\\（启动器依赖目录，别删）")
    return problems


def child_env(extra: dict | None = None) -> dict:
    """剥掉会污染子进程的变量，再按便携包的约定重建。"""
    drop = {"ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "NODE_ENV",
            "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONEXECUTABLE",
            "PYTHONUSERBASE", "PYTHONNOUSERSITE", "TS_BACKEND_URL"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in drop}
    env["TS_PYTHON"] = str(PY)
    # 「这是便携包」的显式标记：setup 页/后端可以据此走首启向导流程
    env["TS_PORTABLE"] = "1"
    env["TS_PACK_ROOT"] = str(ROOT)
    env["PYTHONPATH"] = str(APP)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["HF_MODULES_CACHE"] = str(APP / "_cache" / "hf_modules")
    if not env.get("HF_HOME"):
        env["HF_HOME"] = str(APP / "_cache" / "hf")
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def pick_port() -> int:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def http_health(port: int, timeout: float = 1.5) -> dict | None:
    """GET /api/health → dict（失败返回 None）。用 http.client，不拉 email 包。"""
    import http.client
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = resp.read(400000)
        if resp.status != 200:
            return None
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def tail(path: Path, n: int = 15) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-n:])
    except OSError:
        return ""


def _invalid_handle(h) -> bool:
    return not h or h == ctypes.c_void_p(-1).value


# ───────────────────────────── 进程 / Job ─────────────────────────────
class _JOBOBJECT_IO_COUNTERS(ctypes.Structure):
    _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong)]


class _JOBOBJECT_BASIC_LIMIT(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", DWORD),
                ("Affinity", ctypes.c_void_p),
                ("PriorityClass", DWORD),
                ("SchedulingClass", DWORD)]


class _JOBOBJECT_EXTENDED_LIMIT(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT),
                ("IoInfo", _JOBOBJECT_IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class Job:
    """KILL_ON_JOB_CLOSE：句柄一关（含启动器被强杀）整棵树全灭。"""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    def __init__(self) -> None:
        self.handle = _CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("CreateJobObject 失败")
        info = _JOBOBJECT_EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _SetInformationJobObject(self.handle,
                                      self.JobObjectExtendedLimitInformation,
                                      ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            log("SetInformationJobObject 失败（崩溃时可能留残进程）")

    def add(self, pid: int) -> bool:
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        h = _OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not h:
            log(f"OpenProcess({pid}) 失败，无法加入 Job")
            return False
        try:
            ok = bool(_AssignProcessToJobObject(self.handle, h))
            if not ok:
                log(f"AssignProcessToJobObject({pid}) 失败 "
                    f"err={ctypes.get_last_error()}")
            return ok
        finally:
            _CloseHandle(h)

    def kill(self) -> None:
        if self.handle:
            _TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            _CloseHandle(self.handle)
            self.handle = None


def _process_path(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = _OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = DWORD(len(buf))
        if _QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _CloseHandle(h)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", DWORD),
                ("cntUsage", DWORD),
                ("th32ProcessID", DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", DWORD),
                ("cntThreads", DWORD),
                ("th32ParentProcessID", DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def iter_processes() -> list[tuple[int, int, str, str]]:
    """[(pid, ppid, exe 路径, exe 文件名)]"""
    TH32CS_SNAPPROCESS = 0x00000002
    out: list[tuple[int, int, str, str]] = []
    snap = _CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if _invalid_handle(snap):
        return out
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not _Process32FirstW(snap, ctypes.byref(entry)):
            return out
        while True:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            name = entry.szExeFile
            if pid:
                path = _process_path(pid)
                if path:
                    out.append((pid, ppid, path, name))
            if not _Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        _CloseHandle(snap)
    return out


def _protected_pids(procs: list[tuple[int, int, str, str]]) -> set[int]:
    """自己和「PyInstaller onefile 的父 bootloader」都不能被杀。

    onefile 会跑成 父(引导器) → 子(真正的 python 代码) 两个同 exe 进程；
    --stop 时只排除自己会把父进程一起杀掉，输出管道断开。
    """
    protect = {os.getpid()}
    info = {p[0]: p for p in procs}
    cur = os.getpid()
    for _ in range(4):
        row = info.get(cur)
        if not row:
            break
        parent = row[1]
        prow = info.get(parent)
        if not prow:
            break
        if os.path.normcase(prow[2]) == os.path.normcase(sys.executable):
            protect.add(parent)
            cur = parent
        else:
            break
    return protect


def _under_root(path: str) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(path))
        r = os.path.normcase(os.path.abspath(str(ROOT)))
        return p == r or p.startswith(r + "\\")
    except (OSError, ValueError):
        return False


def kill_tree_under_root(verbose: bool = False) -> list[tuple[int, str]]:
    """结束所有 exe 路径在本目录下的进程（自己除外），启动器最后一个杀。"""
    killed: list[tuple[int, str]] = []
    for _round in range(3):
        procs = iter_processes()
        protect = _protected_pids(procs)
        targets = [(pid, path, name)
                   for pid, _ppid, path, name in procs
                   if pid not in protect and _under_root(path)]
        if not targets:
            break
        targets.sort(key=lambda t: (t[2].lower().startswith("terrastory"), t[0]))
        for pid, path, name in targets:
            PROCESS_TERMINATE = 0x0001
            SYNCHRONIZE = 0x00100000
            h = _OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
            if not h:
                continue
            try:
                if _TerminateProcess(h, 1):
                    killed.append((pid, path))
                    _WaitForSingleObject(h, 1500)
            finally:
                _CloseHandle(h)
        time.sleep(0.25)
    if verbose:
        for pid, path in killed:
            print(f"  已结束 {pid:>7}  {path}")
    return killed


# ───────────────────────────── 控制台 ─────────────────────────────
class Console:
    """windowed exe 默认没有控制台：优先复用父控制台，其次分配一个。"""

    STD_OUTPUT_HANDLE = -11
    FILE_TYPE_CHAR = 0x0002
    FILE_TYPE_DISK = 0x0001
    FILE_TYPE_PIPE = 0x0003

    def __init__(self) -> None:
        self.allocated = False
        self.mode = "none"
        if sys.stdout is not None and sys.stdout.isatty():
            self.mode = "inherited"        # 从源码直接跑（开发态）
            return
        try:
            self._setup()
        except Exception:                  # 控制台只用于排障，失败别挡路
            self.mode = "none"

    def _setup(self) -> None:
        hout = _GetStdHandle(self.STD_OUTPUT_HANDLE)
        htype = _GetFileType(hout) if not _invalid_handle(hout) else 0
        if not _invalid_handle(hout) and htype in (self.FILE_TYPE_DISK,
                                                   self.FILE_TYPE_PIPE):
            self._adopt(hout, sys.stdout)
            self._adopt(hout, sys.stderr)
            self.mode = "redirected"
            return
        if not _AttachConsole(-1):
            if not _GetConsoleWindow():
                if not _AllocConsole():
                    return
                self.allocated = True
        self._reopen()
        self.mode = "console"

    @staticmethod
    def _adopt(handle, stream) -> None:
        import msvcrt
        try:
            fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY)
            fh = open(fd, "w", encoding="utf-8", errors="replace", buffering=1)
            if stream is sys.stdout:
                sys.stdout = fh
            else:
                sys.stderr = fh
        except Exception:
            pass

    @staticmethod
    def _reopen() -> None:
        try:
            sys.stdout = open("CONOUT$", "w", encoding="utf-8",
                              errors="replace", buffering=1)
        except OSError:
            pass
        try:
            sys.stderr = open("CONOUT$", "w", encoding="utf-8",
                              errors="replace", buffering=1)
        except OSError:
            pass
        try:
            sys.stdin = open("CONIN$", "r", encoding="utf-8",
                             errors="replace", buffering=1)
        except OSError:
            pass

    def pause(self, msg: str = "按回车键退出…") -> None:
        """只在有新控制台时停一下，否则窗口一闪就没了。"""
        if sys.stdin is None or not (self.allocated or self.mode == "console"):
            return
        try:
            if sys.stdout is not None:
                sys.stdout.write("\n" + msg + "\n")
                sys.stdout.flush()
            sys.stdin.readline()
        except Exception:
            pass


def run_streaming(cmd: list[str], cwd: str, env: dict) -> int:
    """跑子进程并把输出逐行转发到当前控制台/管道。

    windowed onefile 里「让子进程继承 stdout」不可靠（PyInstaller 的引导器
    会把 std 句柄置空），所以这里自己接管道再转发。
    """
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=1, universal_newlines=True,
            encoding="utf-8", errors="replace")
    except OSError as exc:
        print_line(f"[ERROR] 起不了子进程：{exc}")
        return 2
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                if sys.stdout is not None:
                    try:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    except Exception:
                        pass
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
    return proc.wait()


def print_line(text: str = "") -> None:
    if sys.stdout is None:
        return
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        pass


# ───────────────────────────── Win32 对话框 ─────────────────────────────
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_KEYDOWN = 0x0100
WM_SETFONT = 0x0030
WM_SETTEXT = 0x000C
WM_APP = 0x8000
SW_SHOW = 5
SW_RESTORE = 9
BS_PUSHBUTTON = 0x00000000
BS_DEFPUSHBUTTON = 0x00000001
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_TABSTOP = 0x00010000
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_MINIMIZEBOX = 0x00020000
SS_LEFT = 0x00000000
SS_NOPREFIX = 0x00000080
COLOR_BTNFACE = 15
DEFAULT_CHARSET = 1
CLEARTYPE_QUALITY = 5
FW_NORMAL = 400
FW_BOLD = 700
IDC_ARROW = 32512
IDI_APP = 1  # PyInstaller 为 --icon 的第一个图标组分配的资源编号。


def _dpi() -> int:
    try:
        dc = _GetDC(None)
        if not dc:
            return 96
        value = _GetDeviceCaps(dc, 90)      # LOGPIXELSY
        _ReleaseDC(None, dc)
        return int(value) or 96
    except Exception:
        return 96


def _mkfont(pt: int, bold: bool = False):
    dpi = _dpi()
    height = -int(round(pt * dpi / 72.0))
    for face in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"):
        h = _CreateFontW(height, 0, 0, 0, FW_BOLD if bold else FW_NORMAL,
                         0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY,
                         0, face)
        if h:
            return h
    return None


_FONTS: dict[str, object] = {}


def _fonts():
    if not _FONTS:
        _FONTS["head"] = _mkfont(14, True)
        _FONTS["body"] = _mkfont(10)
    return _FONTS["body"], _FONTS["head"]


def _set_font(hwnd, font) -> None:
    if hwnd and font:
        _SendMessageW(hwnd, WM_SETFONT, int(font), 1)


def _center_rect(w: int, h: int) -> tuple[int, int]:
    cx = _GetSystemMetrics(0)          # SM_CXSCREEN
    cy = _GetSystemMetrics(1)          # SM_CYSCREEN
    return max(0, (cx - w) // 2), max(0, (cy - h) // 3)


def _msg_loop() -> None:
    msg = wintypes.MSG()
    while _GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        _TranslateMessage(ctypes.byref(msg))
        _DispatchMessageW(ctypes.byref(msg))


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", HINSTANCE),
                ("hIcon", HANDLE),
                ("hCursor", HANDLE),
                ("hbrBackground", HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


_CLASSES: set[str] = set()


def _register_class(name: str, proc) -> bool:
    wc = WNDCLASSW()
    wc.style = 0x0002 | 0x0001          # CS_HREDRAW | CS_VREDRAW
    wc.lpfnWndProc = proc
    wc.hInstance = _GetModuleHandleW(None)
    if getattr(sys, "frozen", False):
        wc.hIcon = _LoadIconW(wc.hInstance, IDI_APP)
    wc.hCursor = _LoadCursorW(None, IDC_ARROW)
    wc.hbrBackground = HANDLE(COLOR_BTNFACE + 1)
    wc.lpszClassName = name
    if name in _CLASSES:
        return True
    ctypes.set_last_error(0)
    atom = _RegisterClassW(ctypes.byref(wc))
    if not atom:
        err = ctypes.get_last_error()
        if err == 1410:            # ERROR_CLASS_ALREADY_EXISTS
            _CLASSES.add(name)
            return True
        log(f"RegisterClassW({name}) 失败 err={err}")
        return False
    _CLASSES.add(name)
    return True


def _adjust(size_w: int, size_h: int, style: int) -> tuple[int, int]:
    r = wintypes.RECT(0, 0, size_w, size_h)
    _AdjustWindowRectEx(ctypes.byref(r), style, False, 0)
    return r.right - r.left, r.bottom - r.top


def message_box(text: str, title: str = APP_TITLE, flags: int = 0x10) -> None:
    _MessageBoxW(None, text, title, flags)


DIALOG_STYLE = WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX
BTN = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON
STC = WS_CHILD | WS_VISIBLE | SS_LEFT | SS_NOPREFIX


class Splash:
    """启动等待窗：进度文字 + 后台线程干活，干完自己关。"""

    def __init__(self, work) -> None:
        self._work = work
        self._done = threading.Event()
        self._cancelled = False
        self._hwnd = None
        self._label = None
        self._proc = WNDPROC(self._wndproc_safe)
        self._ticks = 0

    def _wndproc_safe(self, hwnd, msg, wp, lp):
        try:
            return self._wndproc(hwnd, msg, wp, lp)
        except Exception as exc:                       # pragma: no cover
            log(f"启动窗异常 msg={msg}: {exc!r}")
            return _DefWindowProcW(hwnd, msg, wp, lp)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_TIMER:
            self._ticks += 1
            if self._label:
                _SetWindowTextW(self._label, "正在启动" + "." * (self._ticks % 4))
            return 0
        if msg == WM_APP + 1:                     # 后台线程干完了
            _DestroyWindow(hwnd)
            return 0
        if msg == WM_CLOSE:
            self._cancelled = True
            _DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            _KillTimer(hwnd, 1)
            _PostQuitMessage(0)
            return 0
        return _DefWindowProcW(hwnd, msg, wp, lp)

    def _worker(self) -> None:
        try:
            self._work()
        except Exception as exc:                   # pragma: no cover
            log(f"启动任务异常: {exc!r}")
        finally:
            self._done.set()
            if self._hwnd:
                _PostMessageW(self._hwnd, WM_APP + 1, 0, 0)

    def run(self) -> bool:
        """返回 True = 正常结束；False = 用户取消。"""
        s = max(1.0, _dpi() / 96.0)
        cw, ch = int(470 * s), int(150 * s)
        ww, wh = _adjust(cw, ch, DIALOG_STYLE)
        x, y = _center_rect(ww, wh)
        cls = "TerraStorySplash_%x" % id(self)
        if not _register_class(cls, self._proc):
            self._work()                           # 画不出来就直接干
            return True
        hinst = _GetModuleHandleW(None)
        self._hwnd = _CreateWindowExW(
            0, cls, APP_TITLE, DIALOG_STYLE, x, y, ww, wh,
            None, None, hinst, None)
        if not self._hwnd:
            self._work()
            return True
        body, head = _fonts()
        m = int(22 * s)
        h_head = _CreateWindowExW(
            0, "STATIC", "泰拉故事 · 便携版", STC,
            m, m, cw - 2 * m, int(30 * s), self._hwnd, None, hinst, None)
        _set_font(h_head, head)
        self._label = _CreateWindowExW(
            0, "STATIC", "正在启动", STC,
            m, m + int(38 * s), cw - 2 * m, int(24 * s),
            self._hwnd, None, hinst, None)
        _set_font(self._label, body)
        h_hint = _CreateWindowExW(
            0, "STATIC", "首次启动要加载依赖，可能需要十几秒；关掉这个窗口可以取消。",
            STC, m, m + int(68 * s), cw - 2 * m, int(40 * s),
            self._hwnd, None, hinst, None)
        _set_font(h_hint, body)
        _SetTimer(self._hwnd, 1, 400, None)
        _ShowWindow(self._hwnd, SW_SHOW)
        _UpdateWindow(self._hwnd)
        _SetForegroundWindow(self._hwnd)
        threading.Thread(target=self._worker, daemon=True).start()
        _msg_loop()
        self._hwnd = None
        if self._cancelled:
            return False
        self._done.wait(3)
        return True


# ───────────────────────────── 后端 ─────────────────────────────
class Backend:
    def __init__(self) -> None:
        self.port = 0
        self.proc: subprocess.Popen | None = None
        self.job = Job()
        self.error = ""
        self.ok = False
        self.log_fh = None

    def start(self) -> bool:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self.log_fh = open(BACKEND_LOG, "ab")
        except OSError:
            self.log_fh = None
        for attempt in range(3):
            port = pick_port()
            cmd = [str(PY), "-u", "-m", "uvicorn", "app:app",
                   "--host", "127.0.0.1", "--port", str(port),
                   "--log-level", "warning"]
            log(f"启动后端 #{attempt + 1}：port={port}")
            try:
                self.proc = subprocess.Popen(
                    cmd, cwd=str(APP), env=child_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=self.log_fh or subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
            except OSError as exc:
                self.error = f"起不了包内 Python：{exc}"
                return False
            self.job.add(self.proc.pid)
            self.port = port
            if self.wait_ready():
                self.ok = True
                return True
            alive = self.proc.poll() is None
            self.stop()
            if alive:
                break       # 进程活着却没就绪 = 慢/卡，换端口没意义
            log("后端进程秒退（可能端口被抢），换端口再试")
        return False

    def wait_ready(self) -> bool:
        deadline = time.monotonic() + BACKEND_HEALTH_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                self.error = "后端进程已退出（返回码 %s）" % self.proc.returncode
                return False
            if http_health(self.port):
                log(f"后端就绪：http://127.0.0.1:{self.port}/api/health")
                return True
            time.sleep(0.35)
        self.error = f"等 /api/health 超时（{BACKEND_HEALTH_TIMEOUT:.0f} 秒）"
        return False

    def stop(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(2)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except OSError:
                pass
            self.proc = None
        try:
            self.job.kill()
        except OSError:
            pass
        if self.log_fh is not None:
            try:
                self.log_fh.close()
            except OSError:
                pass
            self.log_fh = None


def _backend_error_text(backend: Backend) -> str:
    detail = tail(BACKEND_LOG, 12)
    parts = ["启动失败：" + (backend.error or "未知原因")]
    if detail:
        parts.append("\n最后几行后端日志：\n" + detail)
    parts.append(f"\n完整日志：{BACKEND_LOG}")
    parts.append("排障：双击 check.bat 或运行 TerraStory.exe --check 自检。")
    return "\n".join(parts)


def focus_existing() -> bool:
    """把本目录下已在运行的窗口提到前台。返回是否找到窗口。"""
    me = os.getpid()
    found: list = []
    titled: list = []

    def cb(hwnd, _lp):
        try:
            if not _IsWindowVisible(hwnd):
                return True
            pid = DWORD(0)
            _GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in (0, me):
                return True
            path = _process_path(pid.value)
            if path and _under_root(path):
                found.append(hwnd)
                if _GetWindowTextLengthW(hwnd) > 0:
                    titled.append(hwnd)
        except Exception:
            pass
        return True

    try:
        _EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        return False
    targets = titled or found
    if not targets:
        return False
    for hwnd in targets:
        try:
            _ShowWindow(hwnd, SW_RESTORE)
            _SetForegroundWindow(hwnd)
        except Exception:
            pass
    return True


class SingleInstance:
    def __init__(self) -> None:
        name = "Local\\TerraStoryLauncher_" + hashlib.sha1(
            str(ROOT).lower().encode("utf-8")).hexdigest()[:16]
        ctypes.set_last_error(0)
        self.handle = _CreateMutexW(None, True, name)
        self.already = ctypes.get_last_error() == 183      # ERROR_ALREADY_EXISTS

    def close(self) -> None:
        if self.handle:
            _CloseHandle(self.handle)
            self.handle = None


# ───────────────────────────── 启动主流程 ─────────────────────────────
def cmd_start() -> int:
    """只做三件事：起后端 → 起 Electron → 退出时收尾。

    包体检（分片不全 / 依赖缺失 / 布局问题）不弹对话框，写进
    app/data/.pack-health.json + 环境变量，交给界面里的 setup / broken 页显示。
    """
    log(f"启动器 v{VERSION} 启动：ROOT={ROOT}（泰拉故事 v{app_version() or '?'}）")
    for key in ("PATH", "ELECTRON_RUN_AS_NODE", "NODE_OPTIONS",
                "PYTHONHOME", "PYTHONPATH", "TS_PYTHON"):
        log(f"  env {key}={os.environ.get(key)!r}")

    if not ELECTRON.is_file() or not (DESKTOP / "main.js").is_file():
        # 连 Electron 都起不来 = 唯一需要弹系统提示的极端情况
        msg = ("安装包不完整：缺少 runtime\\electron 或 app\\desktop 的启动文件。\n\n"
               "如果这是分片压缩包，请把 part1of2.zip 和 part2of2.zip 都解压到"
               "同一个目录（会合并/覆盖），再重新运行。\n\n"
               "参考 README.txt 的「两个分片都要解压到同一个目录」。")
        log("安装包不完整（缺 Electron 运行时），无法进入界面")
        message_box(msg, APP_TITLE + " · 安装包不完整", 0x10)
        return 2

    single = SingleInstance()
    if single.already:
        log("已有实例在运行")
        if focus_existing():
            log("已聚焦已有窗口")
            return 3
        return 3

    health = collect_pack_health()
    health_path = write_pack_health(health)
    extra = health_env(health)
    log("包健康：v%s，分片 %s/%s（%s），缺依赖 %s，布局问题 %s（快照：%s）" % (
        health["version"] or "?",
        health["part_index"], health["parts"],
        "齐" if health["part_ok"] else "不全",
        health["deps_missing"] or "无",
        health["layout_problems"] or "无",
        health_path or "写不了"))

    backend = Backend()
    electron: subprocess.Popen | None = None
    try:
        if health["deps_missing"]:
            log("关键依赖缺失（%s）：跳过 uvicorn，直接启动 Electron，"
                "由界面显示「安装包不完整 / 可能没解压第 2 片」"
                % ",".join(health["deps_missing"]))
        else:
            def work() -> None:
                backend.start()

            if not Splash(work).run():
                log("用户在启动窗取消")
                backend.stop()
                return 0
            if not backend.ok:
                # 不弹窗：把错误写进日志/环境，交给界面里的后端失败态
                log("后端启动失败：" + (backend.error or "?"))
                extra["TS_BACKEND_ERROR"] = (backend.error or "")[:300]

        if backend.ok:
            extra["TS_BACKEND_URL"] = f"http://127.0.0.1:{backend.port}"
        env = child_env(extra)
        log(f"拉起 Electron：{ELECTRON} {DESKTOP}")
        elog = None
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            elog = open(LOG_DIR / "electron.log", "ab", buffering=0)
        except OSError:
            elog = None
        try:
            electron = subprocess.Popen(
                [str(ELECTRON), str(DESKTOP)], cwd=str(APP), env=env,
                stdin=subprocess.DEVNULL,
                stdout=elog or subprocess.DEVNULL, stderr=subprocess.STDOUT,
                close_fds=True)
        except OSError as exc:
            log(f"Electron 起不来：{exc!r}")
            return 1
        backend.job.add(electron.pid)
        rc = electron.wait()
        log(f"Electron 退出，返回码 {rc}")
        if elog is not None:
            try:
                elog.close()
            except OSError:
                pass
        return rc
    except KeyboardInterrupt:
        return 0
    except Exception as exc:                     # pragma: no cover
        import traceback
        log("启动器异常：\n" + traceback.format_exc())
        message_box(f"启动器异常：\n{exc}\n\n日志：{LOG_PATH}", APP_TITLE, 0x10)
        return 1
    finally:
        if electron is not None and electron.poll() is None:
            try:
                electron.kill()
            except OSError:
                pass
        try:
            backend.stop()
        finally:
            single.close()


def cmd_stop() -> int:
    console = Console()
    print_line("正在结束本目录启动的进程…")
    print_line(f"  目录：{ROOT}")
    killed = kill_tree_under_root(verbose=True)
    if not killed:
        print_line("没有找到本目录启动的进程（可能已经关了）。")
    else:
        print_line(f"已结束 {len(killed)} 个进程。")
    log(f"--stop 结束 {len(killed)} 个进程")
    console.pause()
    return 0


def cmd_check(extra: list[str]) -> int:
    console = Console()
    problem = pack_completeness_problem()
    if problem:
        print_line("[安装包不完整]")
        print_line(problem)
        console.pause()
        return 2
    missing = check_runtime_deps()
    if missing:
        print_line("[缺少运行依赖] " + "、".join(missing))
        print_line("如果这是分片压缩包，很可能是没解压第 2 片："
                   "把所有 part 都解压到同一个目录后重试。")
        console.pause()
        return 2
    if not PY.is_file():
        print_line(f"[ERROR] 缺 {PY}\n        分片压缩包要全部解压到同一个目录。")
        console.pause()
        return 2
    if not SELFCHECK.is_file():
        print_line(f"[ERROR] 缺 {SELFCHECK}")
        console.pause()
        return 2
    cmd = [str(PY), str(SELFCHECK)] + list(extra)
    log(f"自检：{subprocess.list2cmdline(cmd)}（控制台模式 {console.mode}）")
    rc = run_streaming(cmd, str(ROOT), child_env())
    print_line(f"\n自检退出码 {rc}（0 = 正常）")
    console.pause()
    return rc


def cmd_prepare(extra: list[str]) -> int:
    """只跑首次准备（控制台流式输出，不弹任何窗口）。

    界面里的 setup 页负责常规下载；这个开关留给排障 / 无界面环境。
    """
    console = Console()
    problem = pack_completeness_problem()
    if problem:
        print_line("[安装包不完整]")
        print_line(problem)
        console.pause()
        return 2
    missing = check_runtime_deps()
    if missing:
        print_line("[缺少运行依赖] " + "、".join(missing))
        print_line("如果这是分片压缩包，很可能是没解压第 2 片。")
        console.pause()
        return 2
    if not PY.is_file():
        print_line(f"[ERROR] 缺 {PY}（分片压缩包要全部解压到同一个目录）")
        console.pause()
        return 2
    args = [str(PY), "-u", "-m", "pipeline.bootstrap"] + list(extra)
    log(f"首次准备（控制台）：{subprocess.list2cmdline(args)}")
    rc = run_streaming(args, str(APP), child_env())
    print_line(f"\n首次准备退出码 {rc}"
               f"（0 = 全部完成；1 = 有失败；2 = 仍有缺失）")
    console.pause()
    return rc


def cmd_probe(argv: list[str]) -> int:
    out: str | None = None
    for i, a in enumerate(argv):
        if a == "--json" and i + 1 < len(argv):
            out = argv[i + 1]
        elif a.startswith("--json="):
            out = a.split("=", 1)[1]
    info = {
        "name": "TerraStory",
        "version": VERSION,
        "app_version": app_version(),
        "pack_parts": int(pack_info().get("parts") or 0),
        "part_ok": (int(pack_info().get("parts") or 0) <= 1
                    or PART2_MARKER.is_file()),
        "frozen": FROZEN,
        "root": str(ROOT),
        "exe": str(Path(sys.executable)),
        "python_exe": str(PY),
        "python_ok": PY.is_file(),
        "electron_ok": ELECTRON.is_file(),
        "app_ok": (APP / "app.py").is_file(),
        "readme_ok": README.is_file(),
        "internal_ok": (ROOT / "_internal").is_dir(),
        "python_version": sys.version.split()[0],
        "problems": layout_problems(),
    }
    text = json.dumps(info, ensure_ascii=False, indent=1)
    if out:
        try:
            Path(out).write_text(text, encoding="utf-8")
        except OSError as exc:
            log(f"--probe 写文件失败：{exc!r}")
            return 1
    else:
        print_line(text)
    return 0 if not info["problems"] else 2


USAGE = f"""泰拉故事 便携版（app v{app_version() or '?'}）· 启动器 v{VERSION}

  TerraStory.exe              启动（双击即可）
  TerraStory.exe --prepare    排障用：控制台跑 pipeline.bootstrap（下载素材，约 8 GB）
                               可跟参数，如 --check / --only assets
  TerraStory.exe --check      只自检，输出可读报告后退出
  TerraStory.exe --stop       停止本目录启动的进程
  TerraStory.exe --version    显示版本
  TerraStory.exe --probe --json <路径>   构建期探针（写 JSON）

包根：{ROOT}
日志：{LOG_PATH}
"""


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    args = argv[1:]
    first = args[0].lower() if args else ""
    try:
        if first in ("--version", "-v"):
            console = Console()
            av = app_version()
            print_line(f"泰拉故事 便携版 v{av or '?'}")
            print_line(f"启动器 TerraStory {VERSION}（PyInstaller onedir）")
            info = pack_info()
            if info:
                print_line(f"分片 {info.get('part_index')}/{info.get('parts')}"
                           f"，版本 {info.get('version')}，构建于 {info.get('built_at')}")
            console.pause()
            return 0
        if first in ("--help", "-h", "/?", "/h"):
            console = Console()
            print_line(USAGE)
            console.pause()
            return 0
        if first in ("", "--start", "-s"):
            return cmd_start()
        if first == "--stop":
            return cmd_stop()
        if first == "--check":
            return cmd_check(args[1:])
        if first == "--prepare":
            return cmd_prepare(args[1:])
        if first == "--probe":
            return cmd_probe(args[1:])
        console = Console()
        print_line(f"不认识的参数：{args[0]}\n")
        print_line(USAGE)
        console.pause()
        return 1
    except Exception as exc:                     # pragma: no cover
        import traceback
        log("未捕获异常：\n" + traceback.format_exc())
        message_box(f"启动器出错：\n{exc}\n\n日志：{LOG_PATH}", APP_TITLE, 0x10)
        return 1


if __name__ == "__main__":
    sys.exit(main())
