# -*- coding: utf-8 -*-
"""ScenarioSimulator 本地验证服务器。

  /            → _probe/oss（宿主页面、CSS、jQuery、sim-voice.js）
  /assets/...  → data/assets（本地镜像的图片/音乐/音效）
  /audio/...   → data/audio（本地 TTS 配音：<sceneId>/index.json + wav）
  /audio       → 列出所有已配好的 sceneId（JSON，方便挑场景）

这样引擎的 system.assetUrl = '/assets/' 就能全部命中本地文件，
宿主注入的配音模块也能直接 fetch /audio/<sceneId>/index.json。

用法：python _probe/sim_server.py [端口]
"""
from __future__ import annotations

import json
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = ROOT / "_probe" / "oss"
ASSETS = ROOT / "data" / "assets"
AUDIO = ROOT / "data" / "audio"


def safe_join(base: Path, rest: str) -> str:
    """防止 .. 跳出根目录。"""
    rest = rest.replace("\\", "/").lstrip("/")
    target = (base / rest).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError:
        return str(base / "__forbidden__")
    return str(target)


def audio_manifest() -> list[dict]:
    out = []
    if AUDIO.is_dir():
        for d in sorted(AUDIO.iterdir()):
            idx = d / "index.json"
            if not (d.is_dir() and idx.is_file()):
                continue
            try:
                data = json.loads(idx.read_text(encoding="utf-8"))
            except Exception:
                continue
            voices = sorted({it.get("voice") for it in data.get("items", []) if it.get("voice")})
            out.append({
                "sceneId": d.name,
                "items": len(data.get("items") or []),
                "voices": voices,
                "totalDur": data.get("totalDur"),
            })
    return out


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:  # noqa: N802
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/assets/"):
            rest = clean[len("/assets/"):]
            # 引擎拼的是 assets/avg/background/...，但镜像时把 avg/ 拉平了
            if rest.startswith("avg/"):
                rest = rest[4:]
            return safe_join(ASSETS, rest)
        if clean.startswith("/audio/"):
            return safe_join(AUDIO, clean[len("/audio/"):])
        return safe_join(PAGES, clean.lstrip("/"))

    def do_GET(self):  # noqa: N802
        clean = self.path.split("?", 1)[0]
        if clean in ("/audio", "/audio/"):
            body = json.dumps(audio_manifest(), ensure_ascii=False, indent=1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def end_headers(self):  # 本地调试：别让浏览器缓存住旧 JS/CSS
        if self.path.split("?")[0].endswith((".js", ".css", ".html")):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt, *args):  # 安静一点
        if "404" in (fmt % args):
            sys.stderr.write("[404] " + (fmt % args) + "\n")


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 7864
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[sim] http://127.0.0.1:{port}/", flush=True)
    print(f"[sim] pages  = {PAGES}", flush=True)
    print(f"[sim] assets = {ASSETS}", flush=True)
    print(f"[sim] audio  = {AUDIO}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
