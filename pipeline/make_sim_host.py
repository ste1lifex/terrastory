# -*- coding: utf-8 -*-
"""把 PRTS 的 Widget:ScenarioSimulator（未混淆的 DOM 版播放引擎）本地跑起来。

它原本是 wiki 小部件：模板传 6 份数据进来，渲染成隐藏的 <pre> 块，
再由一大段内联 JS 读取这些块、驱动 #sys_* 那棵 DOM 树。

这个脚本做的事：
  1. 从 Widget_ScenarioSimulator.raw 里取出 <includeonly> 的 HTML 骨架和全部 <script>
  2. 把 6 个数据块替换成本地内容
  3. 拼成独立 HTML（jQuery / toolbox / preloadjs / 场景 CSS 全部本地引用）
  4. 注入配音模块 sim-voice.js（引擎本身没有配音）

用法：
    python _probe/make_sim_host.py <剧本.txt> [-o 输出.html] [--scene-id ID]
                                   [--audio-scene ID] [--selftest]
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OSS = ROOT / "_probe" / "oss"
RAW = OSS / "Widget_ScenarioSimulator.raw"
AUDIO_ROOT = ROOT / "data" / "audio"

# 配音模块的「规范副本」放 pipeline/oss/（能进 git），_probe/oss/ 是生成目录。
# 构建时同步过来，避免两份漂移。
VOICE_ASSETS = ["sim-voice.js", "sim-voice-selftest.js"]
VOICE_SRC = ROOT / "pipeline" / "oss"

DATA_IDS = ["txt", "back", "char", "audio", "link", "override"]

# 引擎的逻辑画布是 960×540（#sys_main / .common_style / .char_style 全是这个尺寸，
# 槽位坐标 330/480/630 也是按 960 宽算的）。宿主千万别改容器尺寸，
# 只能在外层用 transform 等比放大，否则立绘会挤成一团。
HEAD = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<title>ScenarioSimulator · 本地</title>
<link rel="stylesheet" href="arknights-scenario.css">
<style>
  html, body {
    margin: 0; background: #000;
    display: grid; place-items: center; height: 100vh; overflow: hidden;
  }
  /* 逻辑画布 960×540，保持引擎内部坐标不动，只整体等比缩放。
     用 zoom 而不是 transform：transform 在这个环境里会出现「CSSOM 说是等比
     1.333，实际只缩放了纵向」的怪现象（画面两侧露黑边、舞台左半边点不到）。
     zoom 直接改布局尺寸，绘制/命中测试/引擎读到的尺寸三者一致。 */
  #sim_stage {
    position: relative;
    width: 960px; height: 540px;
    zoom: var(--ts-scale, 1);
  }
  #sys_fullscreen {
    width: 960px; height: 540px;
    position: relative;
  }
  .hidden { display: none !important; }
  /* 和「自动」同一排、在它左边（自动 right:144px，重置 right:0） */
  #button_voice { right: 288px; cursor: pointer; }
  #button_voice.off { color: #808080; }
</style>
</head><body>
"""

TAIL = "</body></html>\n"

FIT_SCRIPT = """<script>
/* 把 960×540 的逻辑画布等比放大到窗口（不改内部任何坐标）
 * ?noscale=1 强制 1:1，用来单独检查引擎自身的构图 */
(function () {
  function fit() {
    var one = /[?&]noscale=1/.test(location.search);
    var k = one ? 1 : Math.min(window.innerWidth / 960, window.innerHeight / 540);
    document.documentElement.style.setProperty('--ts-scale', String(k));
  }
  addEventListener('resize', fit);
  addEventListener('fullscreenchange', fit);
  fit();
  setTimeout(fit, 400);
})();
</script>"""


def load_raw() -> str:
    if not RAW.is_file():
        raise SystemExit(f"缺少 {RAW}")
    return RAW.read_text(encoding="utf-8", errors="replace")


def extract_body(raw: str) -> str:
    i = raw.find("<includeonly>")
    j = raw.rfind("</includeonly>")
    if i < 0 or j < 0:
        raise SystemExit("找不到 <includeonly> 块")
    return raw[i + len("<includeonly>"):j]


def extract_scripts(raw: str) -> list[str]:
    return re.findall(r"<script[^>]*>(.*?)</script>", raw, re.S)


def fill_data(body: str, data: dict[str, str]) -> str:
    """把 <pre id="datas_X"><!--{$...}--></pre> 换成我们的内容（需 HTML 转义）。"""
    for key in DATA_IDS:
        payload = html.escape(data.get(key, ""), quote=False)
        pat = re.compile(
            r'<pre([^>]*?)id="datas_' + key + r'"([^>]*)>.*?</pre>', re.S)
        repl = lambda m: f'<pre{m.group(1)}id="datas_{key}"{m.group(2)}>{payload}</pre>'
        body, n = pat.subn(repl, body, count=1)
        if n == 0:
            print(f"  [warn] 没找到 datas_{key} 占位", flush=True)
    return body


def read_data_file(name: str) -> str:
    p = OSS / f"w_{name}.raw"
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")


def guess_audio_scene(script_path: Path) -> str:
    """剧本 level_act53side_08_end.txt → data/audio/ 里后缀匹配的 sceneId。"""
    stem = script_path.stem
    if not AUDIO_ROOT.is_dir():
        return ""
    hits = [p.name for p in AUDIO_ROOT.iterdir()
            if p.is_dir() and (p.name == stem or p.name.endswith("_" + stem))]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        print(f"  [warn] 剧本 {stem} 对应多个配音目录 {hits}，请用 --audio-scene 指定")
    return ""


def inject_voice_button(body: str) -> str:
    """在「自动/重置」同一排再加一个配音开关。"""
    m = re.search(r'<div class="button_style right forbid" id="button_reset"></div>', body)
    if not m:
        print("  [warn] 没找到 button_reset，配音开关按钮未注入", flush=True)
        return body
    btn = ('\n\t\t<div class="button_style right" id="button_voice" '
           'title="本地 TTS 配音开/关">配音:开</div>')
    return body[:m.end()] + btn + body[m.end():]


def build(script_path: Path, scene_id: str = "", selftest: bool = False) -> str:
    raw = load_raw()
    body = extract_body(raw)
    scripts = extract_scripts(raw)
    # 前两个 script 块是空的（<script src=...> 被正则抓成空串），跳过
    inline = [s for s in scripts if s.strip()]
    print(f"  内联脚本 {len(inline)} 块，共 {sum(len(s) for s in inline)} 字符", flush=True)

    # 优先用 build_sim_data.py 产出的本地化数据（离线可用）；
    # 没有就退回 PRTS 的原始数据表（需要联网）。
    sim = OSS / "sim-data.json"
    if sim.is_file():
        pack = json.loads(sim.read_text(encoding="utf-8"))
        char_csv = "\n".join(f"{k},{v}" for k, v in pack["char"].items())
        back_csv = "\n".join(f"{k},{v}" for k, v in pack["back"].items())
        print(f"  使用本地化数据 {sim.name}", flush=True)
        data = {
            "txt": script_path.read_text(encoding="utf-8-sig", errors="replace"),
            "back": back_csv,
            "char": char_csv,
            "audio": pack["audio"],
            "link": pack["link"],
            "override": "",
        }
    else:
        print("  [warn] 没有 sim-data.json，退回 PRTS 原始数据（需联网）", flush=True)
        data = {
            "txt": script_path.read_text(encoding="utf-8-sig", errors="replace"),
            "back": read_data_file("Data_Image"),
            "char": read_data_file("Data_Char"),
            "audio": read_data_file("Data_Audio"),
            "link": "",
            "override": "",
        }
    for k, v in data.items():
        print(f"  datas_{k}: {len(v)} 字符", flush=True)

    body = fill_data(body, data)
    body = inject_voice_button(body)
    # 缩放层放在引擎之外：包一层 #sim_stage
    body = '<div id="sim_stage">\n' + body + '\n</div>'

    if not scene_id:
        scene_id = guess_audio_scene(script_path)
    if scene_id:
        print(f"  配音 sceneId: {scene_id}", flush=True)
    else:
        print("  [warn] 没猜出配音 sceneId，页面需手动带 ?audio=<sceneId>", flush=True)

    parts = [HEAD]
    # 引擎里 `var system = { assetUrl: 'https://torappu.prts.wiki/assets/', ... }`。
    # 音频/背景的 URL 在「数据加载」阶段就被拼好了，晚于我们 1.2s 的钩子，
    # 所以必须在赋值瞬间把 assetUrl 改掉 —— 用一个 setter 劫持。
    parts.append('''<script>
(function () {
  var real = null;
  Object.defineProperty(window, 'system', {
    configurable: true,
    get: function () { return real; },
    set: function (v) {
      try { v.assetUrl = '/assets/'; v.sourceUrl = '/assets/'; } catch (e) {}
      real = v;
    }
  });
})();
</script>''')
    # PRTS 是 wiki 小部件，依赖 MediaWiki 的两个全局：window.RLQ（资源加载队列）
    # 和 window.mw（config / Api）。宿主不是 wiki，这里补最小垫片。
    # 关键：没有 RLQ，引擎最后那段 `(window.RLQ||[]).push(["jquery", fn])` 只会
    # 被塞进一个普通数组、永远不执行 —— 于是 $.prototype.fadeToExit 从未定义，
    # 剧情里第二次 [Background] 就抛 "fadeToExit is not a function"，
    # 整条 txt_next 断掉、剧情卡住。垫片之后 fadeToExit 正常、昵称也回退到「博士」。
    parts.append('''<script>
window.mw = window.mw || {
  config: {
    values: { wgUserGroups: ['user'], wgUserName: null },
    get: function (k) { return (k === 'wgUserName') ? null : null; }
  },
  Api: function () {
    var noop = function () { return { done: noop, fail: noop, always: noop }; };
    return { get: noop, post: noop, getToken: noop };
  }
};
window.RLQ = {
  push: function (args) {
    if (!args) return;
    var list = Array.isArray(args) ? args : [args];
    for (var i = 0; i < list.length; i++) {
      if (typeof list[i] === 'function') {
        try { list[i](); } catch (e) {
          console.warn('[host] RLQ callback failed', e);
        }
      }
    }
  }
};
</script>''')
    # 宿主注入的配音配置（?audio= 优先）
    parts.append('<script>window.__SIM_SCENE__ = %s;</script>'
                 % json.dumps(scene_id, ensure_ascii=False))
    parts.append('<script src="jquery.min.js"></script>')
    parts.append('<script src="krliov.toolbox.js"></script>')
    parts.append('<script src="preloadjs.min.js"></script>')
    parts.append(body)
    for s in inline:
        parts.append("<script>\n" + s + "\n</script>")
    # 自动触发预载：正常流程是长按 1 秒后调 system.preload.start()。
    # system 是顶层 var，所以这里直接调即可（本地验证用）。
    parts.append('''<script>
setTimeout(function () {
  try {
    if (window.system) {
      // 资源根指向本地镜像（/assets/ 由 http server 映射到 data/assets）
      system.assetUrl = '/assets/';
      system.sourceUrl = '/assets/';
      console.log('[host] assetUrl ->', system.assetUrl);
    }
    if (window.system && system.preload && system.preload.start) {
      system.preload.start();
      console.log('[host] preload.start() called');
    } else {
      console.warn('[host] system.preload.start 不可见', typeof window.system);
    }
  } catch (e) { console.error('[host] autostart failed', e); }
}, 1200);
</script>''')
    parts.append(FIT_SCRIPT)
    # 配音模块：只读 #dialog_output，不碰 simulator.js
    parts.append('<script src="sim-voice.js"></script>')
    if selftest:
        parts.append('<script src="sim-voice-selftest.js"></script>')
    parts.append(TAIL)
    return "\n".join(parts)


def sync_voice_assets(out_dir: Path) -> None:
    """把 pipeline/oss 里的配音模块同步到页面目录（页面用相对路径引用）。"""
    for name in VOICE_ASSETS:
        a = VOICE_SRC / name
        if not a.is_file():
            continue
        b = out_dir / name
        if not b.is_file() or a.read_bytes() != b.read_bytes():
            shutil.copy2(a, b)
            print(f"  同步 {name} → {b.parent}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("script", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=OSS / "sim-host.html")
    ap.add_argument("--scene-id", default="",
                    help="配音 sceneId（默认按剧本名在 data/audio/ 里猜）")
    ap.add_argument("--audio-scene", dest="audio_scene", default="",
                    help="同 --scene-id（别名）")
    ap.add_argument("--selftest", action="store_true",
                    help="额外注入 sim-voice-selftest.js（?drive=N 自动推进并统计命中率）")
    args = ap.parse_args()
    if not args.script.is_file():
        raise SystemExit(f"找不到剧本 {args.script}")
    sync_voice_assets(args.out.parent)
    out_html = build(args.script, args.scene_id or args.audio_scene, args.selftest)
    args.out.write_text(out_html, encoding="utf-8")
    print(f"→ {args.out}  ({len(out_html)} 字符)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
