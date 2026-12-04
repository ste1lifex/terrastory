"""测试用后端进程管理（起停 / 等就绪 / 选空闲端口）。

`run_all.py` 用它拉起一个隔离的 uvicorn；`test_api.py` 被单独执行时也用它，
所以每个测试文件都能独立跑：

    python tests/test_api.py
    TS_BASE_URL=http://127.0.0.1:7899 python tests/test_api.py   # 复用已有后端

测试结束（停止后端）后不留下日志/进程：没显式给 log_path 时日志写系统临时目录，
停止时删除；`run_all.py` 给的是 tests/_artifacts/server.log，由它统一清理。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = Path(__file__).resolve().parent / "_artifacts"


def free_port(host: str = "127.0.0.1") -> int:
    """让内核分配一个空闲端口（拿完立刻释放，存在极小竞态，够测试用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 不在仓库里留 __pycache__（测试自身零残留的一部分）
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # AGENTS.md 里的坑：HF_MODULES_CACHE 必须是 Windows 路径
    env.setdefault("HF_MODULES_CACHE", str(ROOT / "_cache" / "hf_modules"))
    return env


class Backend:
    """一个被测 uvicorn 进程。``with Backend() as b:`` 保证退出时被杀掉。"""

    def __init__(
        self,
        python: str | None = None,
        port: int | None = None,
        log_path: Path | None = None,
        ready_timeout: float = 180.0,
        keep_log: bool | None = None,
    ) -> None:
        self.python = python or sys.executable
        self.port = port or free_port()
        self.explicit_log = log_path is not None
        if log_path is None:
            fd, name = tempfile.mkstemp(prefix="ts-test-server-", suffix=".log")
            os.close(fd)
            log_path = Path(name)
        self.log_path = Path(log_path)
        self.keep_log = (not self.explicit_log) if keep_log is None else keep_log
        self.ready_timeout = ready_timeout
        self.proc: subprocess.Popen[bytes] | None = None
        self._log = None

    # -- 生命周期 ---------------------------------------------------
    def start(self) -> "Backend":
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "wb")
        cmd = [
            self.python, "-m", "uvicorn", "app:app",
            "--host", "127.0.0.1", "--port", str(self.port),
            "--log-level", "warning",
        ]
        self.proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=child_env(),
            stdout=self._log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        self.wait_ready()
        return self

    def wait_ready(self) -> None:
        assert self.proc is not None
        deadline = time.monotonic() + self.ready_timeout
        last_err = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"后端进程提前退出（code={self.proc.returncode}）\n{self.log_tail()}"
                )
            try:
                r = requests.get(self.base_url + "/api/health", timeout=2)
                if r.ok:
                    body = r.json()
                    if body.get("ok"):
                        return
            except Exception as e:  # noqa: BLE001 —— 端口还没起来是正常的
                last_err = repr(e)
            time.sleep(0.15)
        raise TimeoutError(
            f"后端 {self.ready_timeout:.0f}s 内没有就绪（{last_err}）\n{self.log_tail()}"
        )

    def wait_search_ready(self, timeout: float = 180.0) -> dict:
        """索引就绪再跑搜索用例；索引过期时启动会后台重建，这里等它。"""
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            try:
                last = requests.get(self.base_url + "/api/search/status", timeout=5).json()
                if last.get("ready"):
                    return last
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)
        raise TimeoutError(f"搜索索引 {timeout:.0f}s 内没有就绪：{last}")

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        if self._log:
            self._log.close()
            self._log = None
        if not self.keep_log:
            try:
                self.log_path.unlink()
            except OSError:
                pass

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def log_tail(self, n: int = 40) -> str:
        try:
            text = self.log_path.read_text("utf-8", errors="replace")
        except OSError:
            return "(没有日志)"
        return "\n".join(text.splitlines()[-n:])

    # -- 上下文管理器 ----------------------------------------------
    def __enter__(self) -> "Backend":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"
