#!/usr/bin/env python
"""泰拉故事 · 一键测试入口。

    python tests/run_all.py                  # 起后端 → A API / B 前端 / C 静态 → 汇总
    python tests/run_all.py --only api       # 只跑后端接口
    python tests/run_all.py --only static,api
    python tests/run_all.py --keep           # 保留截图/日志/Chrome 临时目录（默认成功即清理）
    python tests/run_all.py --base-url http://127.0.0.1:7899   # 复用已有后端

退出码：0 = 全过（没有浏览器的机器只跳过前端）；1 = 有失败OR有残留。
产物：tests/_artifacts/（失败或 --keep 才保留；成功后整目录删除）。
测试自身零残留：后端进程/端口回收、Chrome 临时 user-data-dir 删除、
不在仓库/data/ 下写临时文件；结束时打印「残留检查」。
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
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "data"
ARTIFACTS = HERE / "_artifacts"

if hasattr(sys.stdout, "reconfigure"):        # Windows 控制台默认 GBK，中文/emoji 会炸
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(HERE))
import server as ts_server  # noqa: E402

SUITE_ORDER = ["api", "ui", "static"]
SUITE_NAME = {"api": "A. 后端 API", "ui": "B. 前端页面", "static": "C. 静态检查"}
SUITE_TIMEOUT = {"api": 900, "ui": 900, "static": 1200}

# 搜索索引是「服务端启动自检」会重建的产物（数据过期时），不算测试残留；
# 单独提示，不计入失败。
PRODUCT_MUTABLE = {
    "search_index.json.gz",
    "search_index.meta.json",
    "pinyin_index.json.gz",
    "pinyin_index.meta.json",
}


def log(msg: str = "") -> None:
    print(msg, flush=True)


def banner(title: str) -> None:
    log("")
    log("=" * 78)
    log(f"  {title}")
    log("=" * 78)


# ------------------------------------------------------------------ 残留快照
def remove_dir(path: Path, retries: int = 8) -> bool:
    """Windows 上 rmtree 偶尔因文件句柄延迟释放而留下空目录，重试几次。"""
    for _ in range(retries):
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return True
        except OSError:
            pass
        if not path.exists():
            return True
        time.sleep(0.25)
    try:
        path.rmdir()
    except OSError:
        pass
    return not path.exists()


def snapshot_data() -> dict[str, tuple[int, int]]:
    """data/ 全量的 (size, mtime_ns)；不读内容，只扫元数据。"""
    out: dict[str, tuple[int, int]] = {}
    if not DATA.is_dir():
        return out
    for base, _dirs, names in os.walk(DATA):
        for name in names:
            p = Path(base) / name
            try:
                st = p.stat()
            except OSError:
                continue
            out[p.relative_to(DATA).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


def snapshot_audio_dirs() -> list[str]:
    d = DATA / "audio"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir())


def diff_snapshot(before: dict, after: dict) -> tuple[list[str], list[str], list[str]]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    return added, removed, changed


# ------------------------------------------------------------------ 输出解析
_UT_LAST_LINES = re.compile(r"^(FAIL|ERROR):\s+(.+)$", re.M)
_UT_RAN = re.compile(r"^Ran (\d+) tests? in", re.M)
_UT_FAILED = re.compile(r"^FAILED \((.*)\)$", re.M)


def parse_unittest_output(text: str, rc: int) -> dict:
    ran = int(_UT_RAN.search(text).group(1)) if _UT_RAN.search(text) else 0
    failed = 0
    for m in _UT_FAILED.finditer(text):
        for part in m.group(1).split(","):
            part = part.strip()
            if "=" in part:
                try:
                    failed += int(part.split("=")[1])
                except ValueError:
                    failed += 1
    skipped = len(re.findall(r"\.\.\. skipped", text))
    if failed == 0 and rc != 0:
        failed = ran or 1
    passed = max(0, ran - failed - skipped)
    details = [f"{m.group(1)}: {m.group(2).strip()}" for m in _UT_LAST_LINES.finditer(text)]
    return {
        "ok": rc == 0 and failed == 0,
        "skipped": rc == 0 and ran == 0,
        "ran": ran,
        "passed": passed,
        "failed": failed,
        "skipped_cases": skipped,
        "details": details,
        "output": text,
    }


def parse_ui_output(text: str, rc: int) -> dict:
    m = re.search(r"^##TS_UI_RESULT##(.*)$", text, re.M)
    data = {}
    if m:
        try:
            data = json.loads(m.group(1))
        except ValueError:
            data = {}
    if data.get("skipped") or rc == 3:
        return {
            "ok": True, "skipped": True, "ran": 0, "passed": 0, "failed": 0,
            "skipped_cases": 0, "reason": data.get("reason") or "没有找到浏览器",
            "details": [], "output": text, "ui": data,
        }
    total = int(data.get("total") or 0)
    failed = int(data.get("failed") or 0)
    passed = int(data.get("passed") or 0)
    skipped_cases = int(data.get("skippedCases") or 0)
    details = [
        f"{c.get('name')}: {(c.get('detail') or '').splitlines()[0][:300]}"
        for c in (data.get("cases") or [])
        if not c.get("ok")
    ]
    if not data:
        ok = rc == 0
    else:
        ok = bool(data.get("ok")) and rc == 0
    if not ok and not details:
        details = [line for line in text.splitlines() if line.startswith(("[FAIL]", "[ui]"))][-8:]
    return {
        "ok": ok, "skipped": False, "ran": total - skipped_cases, "passed": passed,
        "failed": failed if failed else (0 if ok else 1),
        "skipped_cases": skipped_cases, "details": details, "output": text, "ui": data,
    }


# ------------------------------------------------------------------ 各套件
def run_process(name: str, cmd: list[str], env: dict, timeout: int) -> dict:
    t0 = time.monotonic()
    try:
        p = subprocess.run(
            cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
        rc = p.returncode
    except FileNotFoundError as e:
        out = f"启动失败：{e}"
        rc = 127
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + f"\n[超时] {timeout}s"
        rc = 124
    elapsed = time.monotonic() - t0
    res = parse_ui_output(out, rc) if name == "ui" else parse_unittest_output(out, rc)
    res["elapsed"] = elapsed
    res["rc"] = rc
    return res


def run_api(python: str, base_url: str, env: dict) -> dict:
    env = dict(env, TS_BASE_URL=base_url)
    return run_process("api", [python, "-m", "unittest", "tests.test_api", "-v"], env, SUITE_TIMEOUT["api"])


def run_static(python: str, env: dict) -> dict:
    return run_process("static", [python, "-m", "unittest", "tests.test_static", "tests.test_face_download", "tests.test_portrait_assets", "tests.test_pack_content", "tests.test_setup_offline", "tests.test_runtime_install", "tests.test_catalog_fallback", "tests.test_story_fallback", "tests.test_catalog_updates", "tests.test_dub_resume", "tests.test_glm_files", "tests.test_dub_jobs", "tests.test_voice_sources", "tests.test_short_voice", "-v"], env, SUITE_TIMEOUT["static"])


def run_ui(base_url: str, env: dict, keep: bool) -> dict:
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        return {
            "ok": True, "skipped": True, "ran": 0, "passed": 0, "failed": 0,
            "skipped_cases": 0, "reason": "没有 node", "details": [], "output": "",
            "elapsed": 0.0, "rc": 3, "ui": {},
        }
    cmd = [node, str(HERE / "test_ui.mjs"), "--base-url", base_url,
           "--artifacts", str(ARTIFACTS / "ui")]
    if keep:
        cmd.append("--keep")
    return run_process("ui", cmd, env, SUITE_TIMEOUT["ui"])


# ------------------------------------------------------------------ 汇总 / 残留检查
def print_suite_result(name: str, res: dict) -> None:
    if res.get("skipped"):
        log(f"  [跳过] {SUITE_NAME[name]:<12} {res.get('reason') or ''}")
        return
    status = "通过" if res["ok"] else "失败"
    counts = f"{res['passed']}/{res['ran']} 通过"
    if res.get("skipped_cases"):
        counts += f" · {res['skipped_cases']} 跳过"
    log(f"  [{status}] {SUITE_NAME[name]:<12} {counts:<16} {res['elapsed']:6.1f}s")
    if not res["ok"]:
        for d in res.get("details", [])[:12]:
            log(f"         - {d}")
        tail = [ln for ln in (res.get("output") or "").splitlines() if ln.strip()][-30:]
        if tail:
            log("         ---- 末段输出 ----")
            for ln in tail:
                log("         " + ln[:400])


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        try:
            p = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return str(pid) in (p.stdout or "")
    try:
        os.kill(pid, 0)          # 只在 POSIX 上用：Windows 的 os.kill(pid,0) 会真杀进程
    except OSError:
        return False
    return True


def port_free(port: int, retries: int = 10) -> bool:
    for i in range(retries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return True
        time.sleep(0.2)
    return False


def print_residue_checks(
    *, keep: bool, overall_ok: bool, backend_pid: int | None, backend_port: int | None,
    data_before: dict, audio_dirs_before: list[str], ui_res: dict | None,
) -> bool:
    """返回 True 表示「没有残留」。失败或 --keep 时保留产物不算残留。"""
    log("")
    log("-" * 78)
    log("  残留检查")
    log("-" * 78)
    issues: list[str] = []

    # 1) _artifacts
    if not keep and overall_ok:
        remove_dir(ARTIFACTS)
    # 只认「有文件」：Windows 上 rmtree 偶尔因为句柄延迟释放留下**空目录**，
    # 那不是过程性产物，不该让整套测试红。
    artifacts_exists = ARTIFACTS.exists() and any(ARTIFACTS.rglob("*"))
    if ARTIFACTS.exists() and not artifacts_exists:
        try:
            ARTIFACTS.rmdir()
        except OSError:
            pass
    if keep:
        log(f"  [保留] _artifacts：--keep 指定保留（{ARTIFACTS}）")
    elif overall_ok:
        if artifacts_exists:
            issues.append(f"_artifacts 成功后未清理：{ARTIFACTS}")
            log(f"  [失败] _artifacts 仍存在：{ARTIFACTS}")
        else:
            log("  [通过] _artifacts 已清理")
    else:
        log(f"  [保留] _artifacts：有失败，保留现场（{ARTIFACTS}）")

    # 2) 后端进程 / 端口
    if backend_port is None:
        log("  [通过] 后端：本轮没有自己起后端（复用外部 --base-url）")
    else:
        alive = pid_alive(backend_pid)
        busy = not port_free(backend_port)
        if alive or busy:
            issues.append(f"后端残留：pid={backend_pid} alive={alive} port={backend_port} busy={busy}")
            log(f"  [失败] 后端残留：pid={backend_pid} alive={alive} port={backend_port} busy={busy}")
        else:
            log(f"  [通过] 后端进程已退出（pid {backend_pid}）、端口 {backend_port} 已释放")

    # 3) data/（测试不允许删/改素材）
    data_after = snapshot_data()
    added, removed, changed = diff_snapshot(data_before, data_after)
    product_changed = sorted(set(changed) & PRODUCT_MUTABLE)
    changed = [c for c in changed if c not in PRODUCT_MUTABLE]
    if added or removed or changed:
        issues.append(f"data/ 被改动：+{len(added)} -{len(removed)} ~{len(changed)}")
        log(f"  [失败] data/ 被改动：+{len(added)} -{len(removed)} ~{len(changed)}")
        for label, items in (("新增", added), ("删除", removed), ("修改", changed)):
            for x in items[:5]:
                log(f"         {label}: {x}")
    else:
        log(f"  [通过] data/ 未变化（{len(data_after)} 个文件）")
    if product_changed:
        log("  [注意] 搜索/拼音索引被服务端自检重建（产品行为，已排除，不算残留）")

    # 4) data/audio 目录
    audio_after = snapshot_audio_dirs()
    if audio_after != audio_dirs_before:
        issues.append(f"data/audio 目录变化：before={len(audio_dirs_before)} after={len(audio_after)}")
        log(f"  [失败] data/audio 目录变化：{audio_dirs_before} -> {audio_after}")
    else:
        log(f"  [通过] data/audio 无新增/删除目录（{len(audio_after)} 个）")

    # 5) Chrome 临时 user-data-dir
    ui = (ui_res or {}).get("ui") or {}
    if not (ui_res and not ui_res.get("skipped")):
        log("  [通过] Chrome：本轮没有启动浏览器")
    elif keep:
        log(f"  [保留] Chrome 临时目录：--keep（{ui.get('chromeProfile') or '?'}）")
    else:
        prof = ui.get("chromeProfile") or ""
        cleaned = ui.get("profileCleaned")
        exited = ui.get("chromeExited")
        exists = bool(prof) and Path(prof).exists()
        if not prof:
            issues.append("Chrome：test_ui 没输出临时目录信息，无法确认清理")
            log("  [失败] Chrome：test_ui 没输出临时目录信息，无法确认清理")
        elif cleaned and not exists:
            log(f"  [通过] Chrome 临时目录已删除、浏览器已退出（exited={exited}）")
        else:
            issues.append(f"Chrome 残留：profile={prof} cleaned={cleaned} exists={exists} exited={exited}")
            log(f"  [失败] Chrome 残留：profile={prof} cleaned={cleaned} exists={exists} exited={exited}")

    # 6) tests/ 下的 Python 字节码（本进程 import server.py 产生）
    pyc = HERE / "__pycache__"
    if pyc.exists():
        try:
            shutil.rmtree(pyc, ignore_errors=True)
        except OSError:
            pass
    if pyc.exists():
        issues.append(f"tests/__pycache__ 未清理：{pyc}")
        log(f"  [失败] tests/__pycache__ 仍在：{pyc}")
    else:
        log("  [通过] tests/__pycache__ 已清理")

    if issues:
        log("")
        log(f"  [失败] 发现 {len(issues)} 项残留")
        return False
    log("")
    log("  [通过] 无残留")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="泰拉故事测试入口")
    ap.add_argument("--only", default="api,ui,static",
                    help="逗号分隔：api,ui,static（默认全部）")
    ap.add_argument("--keep", action="store_true",
                    help="保留截图/日志/Chrome 临时目录（默认成功即清理）")
    ap.add_argument("--base-url", default="", help="复用已有后端（不再自己起）")
    ap.add_argument("--python", default=sys.executable, help="跑测试/后端用的 Python")
    ap.add_argument("--verbose", action="store_true", help="把子进程输出实时打出来")
    args = ap.parse_args()

    selected = [s.strip() for s in args.only.split(",") if s.strip()]
    bad = [s for s in selected if s not in SUITE_ORDER]
    if bad:
        log(f"未知套件：{bad}（可选 {SUITE_ORDER}）")
        return 2
    selected = [s for s in SUITE_ORDER if s in selected]

    if ARTIFACTS.exists() and not args.keep:
        remove_dir(ARTIFACTS)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)

    banner("泰拉故事 · 测试")
    log(f"仓库   ：{ROOT}")
    log(f"Python ：{args.python}")
    log(f"套件   ：{', '.join(SUITE_NAME[s] for s in selected)}")
    log(f"产物   ：{ARTIFACTS}（{'保留' if args.keep else '成功即清理'}）")

    env = ts_server.child_env()
    backend = None
    backend_pid: int | None = None
    backend_port: int | None = None
    data_before = snapshot_data()
    audio_before = snapshot_audio_dirs()

    results: dict[str, dict] = {}
    overall_ok = True
    t0 = time.monotonic()
    try:
        if args.base_url:
            base_url = args.base_url.rstrip("/")
            log(f"后端   ：复用 {base_url}")
        elif any(s in ("api", "ui") for s in selected):
            backend = ts_server.Backend(python=args.python, log_path=ARTIFACTS / "server.log")
            backend_port = backend.port
            log(f"后端   ：启动中（端口 {backend.port}）…")
            backend.start()
            backend_pid = backend.proc.pid if backend.proc else None
            backend.wait_search_ready()
            base_url = backend.base_url
            env["TS_PINYIN_INDEX"] = str(DATA / "pinyin_index.json.gz")
            log(f"后端   ：就绪 {base_url}（pid {backend_pid}）")
        else:
            base_url = ""

        for name in selected:
            banner(SUITE_NAME[name])
            if name == "api":
                res = run_api(args.python, base_url, env)
            elif name == "ui":
                res = run_ui(base_url, env, args.keep)
            else:
                res = run_static(args.python, env)
            results[name] = res
            if args.verbose:
                log(res.get("output") or "")
            print_suite_result(name, res)
            if not res["ok"]:
                overall_ok = False
    except KeyboardInterrupt:
        log("\n被中断")
        overall_ok = False
    except Exception as e:  # noqa: BLE001 —— 起后端失败要给人话，不要 traceback 糊脸
        log(f"\n[测试基础设施失败] {e}")
        overall_ok = False
    finally:
        if backend is not None:
            backend.stop()

    # 成功且没要求保留 → 删掉本轮产物（含 server.log）
    if overall_ok and not args.keep and ARTIFACTS.exists():
        remove_dir(ARTIFACTS)

    banner("汇总")
    for name in selected:
        res = results.get(name)
        if not res:
            log(f"  [未运行] {SUITE_NAME[name]}")
            continue
        if res.get("skipped"):
            log(f"  [跳过]   {SUITE_NAME[name]:<12} {res.get('reason') or ''}")
        else:
            counts = f"{res['passed']}/{res['ran']} 通过"
            if res.get("skipped_cases"):
                counts += f" · {res['skipped_cases']} 跳过"
            log(f"  [{'通过' if res['ok'] else '失败'}]   {SUITE_NAME[name]:<12} {counts} · {res['elapsed']:.1f}s")
    log("")
    log(f"总耗时 {time.monotonic() - t0:.1f}s")

    no_residue = print_residue_checks(
        keep=args.keep, overall_ok=overall_ok, backend_pid=backend_pid, backend_port=backend_port,
        data_before=data_before, audio_dirs_before=audio_before, ui_res=results.get("ui"),
    )
    if not overall_ok:
        log("结果：有失败 ❌")
        if ARTIFACTS.exists():
            log(f"截图 / console 原文 / 后端日志：{ARTIFACTS}")
        if backend is not None:
            log("后端日志末段：")
            for line in backend.log_tail(20).splitlines():
                log("  " + line[:300])
    elif not no_residue:
        log("结果：测试通过，但有残留 ❌（退出码仍为 1）")
    else:
        log("结果：全部通过 ✅（无残留）")
    return 0 if (overall_ok and no_residue) else 1


if __name__ == "__main__":
    sys.exit(main())
