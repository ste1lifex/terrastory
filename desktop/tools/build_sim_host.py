# -*- coding: utf-8 -*-
"""把 PRTS ScenarioSimulator 打包成 Electron 能直接加载的静态宿主页。

和 `pipeline/make_sim_host.py`（只读参考，不改）的区别只有三点：
  1. **数据不内联**：6 个 <pre id="datas_*"> 留空，页面运行时 fetch
     `sim-data.json` + 章节剧本，再填进去（3.6 MB 不进 HTML）
  2. **引擎脚本拆成外链**：原内联脚本写成 engine-1..N.js，页面等数据就绪后
     按原顺序动态注入
  3. **资源根可配**：`window.__SIM_CFG__` 里给 assetBase / dataBase / audioBase，
     Electron 下是 tstory://，浏览器 dev-server 下是 /asset/ /data/ /api/audio/

产物全部落在 `web/sim/`（引擎静态资源从 _probe/oss 复制，不改原文件）。

用法：
    python desktop/tools/build_sim_host.py            # 生成 web/sim/*
    python desktop/tools/build_sim_host.py --check    # 只检查来源是否存在
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]      # F:\terrastory
OSS_CANDIDATES = [ROOT / "pipeline" / "oss", ROOT / "_probe" / "oss"]
OSS = next((q for q in OSS_CANDIDATES if q.is_dir()), OSS_CANDIDATES[0])
OUT = ROOT / "web" / "sim"
RAW_CANDIDATES = [OUT / "Widget_ScenarioSimulator.raw", OSS / "Widget_ScenarioSimulator.raw"]

# 引擎自带的静态资源（原样复制，不改）
# 只放需要「改过」的文件；引擎静态资源（css/jquery/preloadjs/toolbox/ui/fonts）
# 留在 pipeline/oss，由 tstory://web 与 dev-server 的 /sim/ 路由兜底读取，
# 避免把 8.9 MB 字体在仓库里存两份。
STATIC_FILES = [
    "sim-voice.js",
    "sim-voice-selftest.js",
]
STATIC_DIRS: list[str] = []

# 播放控制条的源文件（我们自己的，不在 pipeline/oss 里）
UI_SRC = ROOT / "desktop" / "tools" / "sim-ui.js"

DATA_IDS = ["txt", "back", "char", "audio", "link", "override"]

VOICE_BTN = ('\n\t\t<div class="button_style right" id="button_voice" '
             'title="本地 TTS 配音开/关">配音:开</div>')


def pick_raw() -> Path:
    for p in RAW_CANDIDATES:
        if p.is_file() and p.stat().st_size > 1000:
            return p
    raise SystemExit("找不到 Widget_ScenarioSimulator.raw（_probe/oss 或 web/sim）")


def extract(raw: str) -> tuple[str, list[str]]:
    i = raw.find("<includeonly>")
    j = raw.rfind("</includeonly>")
    if i < 0 or j < 0:
        raise SystemExit("raw 里没有 <includeonly> 块")
    body = raw[i + len("<includeonly>"):j]
    scripts = [s for s in re.findall(r"<script[^>]*>(.*?)</script>", raw, re.S) if s.strip()]
    return body, scripts


def strip_scripts(body: str) -> str:
    """body 里原本带着引擎内联脚本和两个 static.prts.wiki 的外链脚本，全部剥掉：
    内联脚本改由 bootstrap 在数据就绪后按序加载，外链脚本换成 web/sim 下的本地副本。"""
    body = re.sub(r"<script[^>]*>.*?</script>", "", body, flags=re.S)
    # 远程 CSS 也去掉：本地 web/sim/arknights-scenario.css 已在 HEAD 里引了
    body = re.sub(r'<link[^>]*static\.prts\.wiki[^>]*>', "", body)
    return body


def blank_pres(body: str) -> str:
    """把 6 个数据块清空（保留 <pre> 标签本身，运行时填）。"""
    for key in DATA_IDS:
        pat = re.compile(r'(<pre[^>]*id="datas_' + key + r'"[^>]*>).*?(</pre>)', re.S)
        body, n = pat.subn(lambda m: m.group(1) + m.group(2), body, count=1)
        if n == 0:
            print(f"  [warn] 没有 datas_{key} 占位", flush=True)
    return body


def inject_voice_button(body: str) -> str:
    m = re.search(r'<div class="button_style right forbid" id="button_reset"></div>', body)
    if not m:
        print("  [warn] 找不到 button_reset，配音按钮未注入", flush=True)
        return body
    return body[:m.end()] + VOICE_BTN + body[m.end():]


def patch_voice(src: Path, dst: Path) -> None:
    """配音模块的音频根改成可配置（Electron 下是 tstory://audio/）。"""
    s = src.read_text(encoding="utf-8")
    if "__SIM_AUDIO_BASE__" not in s:
        s = s.replace(
            "var url = '/audio/' + encodeURI(state.sceneId) + '/index.json';",
            "var url = (global.__SIM_AUDIO_BASE__ || '/audio/') + encodeURI(state.sceneId) + '/index.json';")
        s = s.replace(
            "var url = '/audio/' + encodeURI(state.sceneId) + '/' + item.file;",
            "var url = (global.__SIM_AUDIO_BASE__ || '/audio/') + encodeURI(state.sceneId) + '/' + item.file;")
        # 头部注释补一行
        s = s.replace("var SELF = 'sim-voice';",
                      "var SELF = 'sim-voice';\n/* -- Electron 集成：音频根可配（见 desktop/tools/build_sim_host.py）-- */", 1)
        # 调试 HUD 每 400ms 刷新进度，逐帧比对时会把画面变脏；?hud=0 关掉
        # 注意：必须放在 setAttribute('style', …) 之后，否则整个 style 会被覆盖回去
        s = s.replace("        document.body.appendChild(hudBox);",
                      "        if (new URLSearchParams(global.location.search).get('hud') === '0') hudBox.style.display = 'none';\n"
                      "        document.body.appendChild(hudBox);")
    dst.write_text(s, encoding="utf-8")


HEAD = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<title>剧情演出 · ScenarioSimulator</title>
<link rel="stylesheet" href="arknights-scenario.css">
<style>
  /* ---------------- 版式：舞台上 + 控制条下 ----------------
     控制条是 #sim_stage 的兄弟节点，在引擎 960×540 画面之外：
     不参与 zoom、不盖画面，窄窗口时压的是舞台缩放比而不是画面内容。 */
  html, body {
    margin: 0; height: 100vh; overflow: hidden; background: #0f0f10;
  }
  body { display: flex; flex-direction: column; }
  #ts_viewport {
    flex: 1 1 auto; min-height: 0; position: relative;
    display: grid; place-items: center; overflow: hidden; background: #000;
  }
  /* 引擎逻辑画布固定 960×540，只能外层 zoom 等比放大（不能用 transform：
     这个 Chromium 上 transform 会只缩纵向，命中区与绘制对不上） */
  #sim_stage { position: relative; width: 960px; height: 540px; zoom: var(--ts-scale, 1); }
  #sys_fullscreen { width: 960px; height: 540px; position: relative; }
  .hidden { display: none !important; }
  #button_voice { right: 288px; cursor: pointer; }
  #button_voice.off { color: #808080; }
  /* 引擎自带的「全屏」（走它自己的 CSS transform 全屏，和 Electron 壳冲突）
     和「报错反馈」（指向 PRTS 的表单，离线没用）都藏掉；
     LOG / LOG ALL / 自动 / 重置 / 配音 保留。 */
  #button_fullscreen, #button_report { display: none !important; }
  /* 引擎给 #sys_main 挂了 transition:all .1s，任何一次样式变化都会被拉成 100ms 动画，
     是「画面一直在动」的放大器。抖动的根因（无限 [CameraShake]）在 BOOTSTRAP 里过滤，
     这里再把这层过渡去掉，静止画面才能逐帧完全一致。 */
  #sys_main { transition: none !important; }
  /* 返回目录（引擎 UI 之外，左上角） */
  #ts_back {
    position: fixed; left: 10px; top: 8px; z-index: 9999;
    font: 13px/1.6 "Microsoft YaHei", system-ui, sans-serif; color: #cfcfcf;
    background: rgba(0,0,0,.55); border: 1px solid rgba(255,255,255,.25);
    padding: 4px 12px; cursor: pointer; letter-spacing: .05em;
  }
  #ts_back:hover { color: #fff; border-color: rgba(255,255,255,.6); }
  #ts_boot {
    position: fixed; inset: 0; display: grid; place-items: center; z-index: 9998;
    background: #000; color: #b9b9b9;
    font: 14px/1.9 "Microsoft YaHei", system-ui, sans-serif; text-align: center;
  }
  #ts_boot b { color: #18d1ff; font-weight: 400; }
  #ts_boot .err { color: #ff7b7b; white-space: pre-wrap; text-align: left; max-width: 900px; }

  /* ---------------- 播放控制条（--ak-* 设计令牌：直角 / #0f0f10 底 / #18d1ff 强调） ----------------
     注意：这里没法引 web/style.css（引擎宿主页是独立页面），所以把用到的那几个
     token 就地声明一份，名字和 web/style.css 保持一致。 */
  #ts_bar {
    --ak-bg-canvas: #0f0f10;
    --ak-bg-surface: #16171a;
    --ak-bg-surface-2: #1d1e21;
    --ak-border: #2f3133;
    --ak-border-subtle: #262729;
    --ak-fg: #f0f0f0;
    --ak-fg-secondary: #c9c9c9;
    --ak-fg-muted: #8d8d8d;
    --ak-accent: #18d1ff;
    --ak-accent-muted: rgba(24, 209, 255, .30);
    --ak-accent-subtle: rgba(24, 209, 255, .10);
    --ak-radius: 0px;
    --ak-font-body: "Source Han Sans SC", "Noto Sans SC", "Microsoft YaHei", system-ui, sans-serif;
    --ak-font-mono: "JetBrains Mono", "SF Mono", Menlo, Consolas, monospace;
    flex: 0 0 auto; height: 68px; box-sizing: border-box;
    display: flex; flex-direction: column; justify-content: center;
    background: var(--ak-bg-canvas); border-top: 1px solid var(--ak-border-subtle);
    color: var(--ak-fg-secondary);
    font-family: var(--ak-font-body); font-size: 12px; line-height: 1;
    user-select: none; -webkit-user-select: none;
  }
  #ts_bar .row { display: flex; align-items: center; gap: 8px; padding: 0 12px; }
  #ts_bar .row1 { height: 42px; }
  #ts_bar .row2 { height: 24px; overflow: hidden; }
  #ts_bar .grp { display: flex; align-items: center; gap: 4px; }
  #ts_bar button {
    height: 26px; padding: 0 9px; box-sizing: border-box;
    background: var(--ak-bg-surface); color: var(--ak-fg-secondary);
    border: 1px solid var(--ak-border); border-radius: var(--ak-radius);
    font: 12px/24px var(--ak-font-body); letter-spacing: .04em;
    cursor: pointer; outline: none;
  }
  #ts_bar button:hover { color: var(--ak-fg); background: var(--ak-bg-surface-2); border-color: var(--ak-accent-muted); }
  #ts_bar button:active { background: var(--ak-bg-surface-2); }
  #ts_bar .ts-rate { min-width: 42px; padding: 0 6px; color: var(--ak-fg-muted); }
  #ts_bar .ts-rate.on, #ts_bar #ts_play.on, #ts_bar #ts_ff.on {
    color: #000; background: var(--ak-accent); border-color: var(--ak-accent);
  }
  #ts_bar #ts_ff { letter-spacing: .08em; }
  #ts_trackwrap {
    flex: 1 1 auto; min-width: 120px; height: 100%;
    display: flex; align-items: center; cursor: pointer; touch-action: none;
  }
  #ts_track {
    position: relative; width: 100%; height: 8px;
    background: var(--ak-bg-surface-2);
    border: 1px solid var(--ak-border-subtle); box-sizing: border-box;
  }
  #ts_track:hover { border-color: var(--ak-accent-muted); }
  #ts_fill {
    position: absolute; left: 0; top: 0; bottom: 0; width: 0;
    background: linear-gradient(90deg, rgba(24,209,255,.35), var(--ak-accent));
    pointer-events: none;
  }
  #ts_thumb {
    position: absolute; top: 50%; left: 0; width: 5px; height: 16px; margin: -8px 0 0 -2px;
    background: var(--ak-accent); box-shadow: 0 0 6px rgba(24,209,255,.55);
    pointer-events: none;
  }
  #ts_track.drag #ts_thumb { background: #fff; }
  #ts_count {
    min-width: 92px; text-align: right;
    font: 11px/1 var(--ak-font-mono); color: var(--ak-fg-muted); letter-spacing: .04em;
  }
  #ts_note {
    display: block; width: 100%; white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; color: var(--ak-fg-muted); font-size: 11px; line-height: 18px;
  }
  #ts_note::before { content: "▸ "; color: var(--ak-accent); }
  /* 配音调试日志：和控制条台词同一行，灰色、单行省略，不抢眼 */
  #sim_voice_hud {
    margin-left: auto; padding-left: 16px;
    color: #7c7c7c;
    /* line-height 必须够高，否则 11px/1 的行盒会把汉字顶部削掉 */
    font: 10.5px/1.7 Consolas, Menlo, monospace;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    max-width: 62%; text-align: right;
  }
</style>
</head><body>
<div id="ts_boot">正在载入演出引擎…<br><span id="ts_boot_sub"></span></div>
<h1 id="firstHeading" style="display:none">剧情演出</h1>
<button id="ts_back" title="返回目录">‹ 返回目录</button>
"""

CONFIG_SCRIPT = """<script>
/* ------------------------------------------------------------------
 * 资源根（Electron: tstory:// ；浏览器 dev-server: /asset/ /data/ /api/audio/）
 * 注意：引擎在「数据加载」阶段就把音频/背景 URL 拼好了（早于任何 setTimeout），
 * 所以必须在 system 赋值的瞬间用 setter 劫持改掉 assetUrl。
 * ------------------------------------------------------------------ */
(function () {
  var TS = location.protocol === 'tstory:';
  var q = new URLSearchParams(location.search);
  var cfg = {
    electron: TS,
    assetBase: TS ? 'tstory://asset/assets/' : '/asset/assets/',
    dataBase:  TS ? 'tstory://local/'        : '/data/',
    audioBase: TS ? 'tstory://audio/'        : '/api/audio/',
    scene: q.get('scene') || q.get('audio') || '',
    back: q.get('back') || '',
    engineCount: %(count)d
  };
  window.__SIM_CFG__ = cfg;
  window.__SIM_AUDIO_BASE__ = cfg.audioBase;

  var real = null;
  Object.defineProperty(window, 'system', {
    configurable: true,
    get: function () { return real; },
    set: function (v) {
      try { v.assetUrl = cfg.assetBase; v.sourceUrl = cfg.assetBase; } catch (e) {}
      real = v;
    }
  });

  /* PRTS 是 wiki 小部件，要补 window.RLQ（资源队列）和 window.mw（config）。
     缺 RLQ 时引擎最后那段 push(["jquery", fn]) 永远不执行 → $.fadeToExit 未定义
     → 第二次 [Background] 就抛错、剧情卡死。 */
  window.mw = window.mw || {
    config: { values: { wgUserGroups: ['user'], wgUserName: null }, get: function () { return null; } },
    user: { isAnon: true, name: null, groups: ['*'] },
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
          try { list[i](); } catch (e) { console.warn('[host] RLQ callback failed', e); }
        }
      }
    }
  };

  /* 返回目录 */
  document.addEventListener('DOMContentLoaded', function () {
    var b = document.getElementById('ts_back');
    if (b) b.addEventListener('click', function () {
      var T = window.terrastory;
      if (!cfg.back) return location.reload();
      if (T && typeof T.nav === 'function') T.nav(cfg.back).catch(function () { location.href = cfg.back; });
      else location.href = cfg.back;
    });
  });
})();
</script>
"""

BAR_HTML = """<div id="ts_bar" role="toolbar" aria-label="演出播放控制">
  <div class="row row1">
    <div class="grp">
      <button id="ts_prev" title="上一句（←）">&#9666;&#9666;</button>
      <button id="ts_play" title="暂停 / 继续（空格）">&#10074;&#10074;</button>
      <button id="ts_next" title="下一句（→）">&#9656;&#9656;</button>
      <button id="ts_ff" title="按住快进（引擎 skip 模式，松手即停）">&#187;&#187; 快进</button>
    </div>
    <div id="ts_trackwrap">
      <div id="ts_track" title="点击 / 拖动跳转（回退会重放画面）">
        <div id="ts_fill"></div>
        <div id="ts_thumb"></div>
      </div>
    </div>
    <div id="ts_count">0 / 0</div>
    <div class="grp" id="ts_rates">
      <button class="ts-rate" data-rate="0.5" title="0.5 倍速">0.5x</button>
      <button class="ts-rate" data-rate="1" title="原速">1x</button>
      <button class="ts-rate" data-rate="1.5" title="1.5 倍速">1.5x</button>
      <button class="ts-rate" data-rate="2" title="2 倍速">2x</button>
      <button class="ts-rate" data-rate="3" title="3 倍速">3x</button>
    </div>
  </div>
  <div class="row row2"><span id="ts_note">等待演出数据…</span><span id="sim_voice_hud"></span></div>
</div>
"""

BOOTSTRAP = r"""<script>
/* 运行时装配：fetch 数据 → 填 6 个 <pre> → 按原顺序加载引擎脚本 → 预载 → 配音 → 控制条 */
(function () {
  var cfg = window.__SIM_CFG__;
  var sub = document.getElementById('ts_boot_sub');
  function step(t) { if (sub) sub.textContent = t; }
  /* 引擎两种读法都有：datas_txt 用 textContent，back/char/audio/link 用 innerHTML。
     所以按 HTML 转义后写 innerHTML —— 两个读法都能拿回原文（直接 textContent 会被
     innerHTML 再转义一次，audio 的 JSON.parse 就炸了）。 */
  function esc(html) {
    return String(html == null ? '' : html)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function setPre(id, txt) {
    var el = document.getElementById('datas_' + id);
    if (el) el.innerHTML = esc(txt);
  }
  function loadScript(src) {
    return new Promise(function (res, rej) {
      var s = document.createElement('script');
      s.src = src;
      s.onload = function () { res(); };
      s.onerror = function () { rej(new Error('脚本加载失败 ' + src)); };
      document.body.appendChild(s);
    });
  }
  /* /assets/xxx → tstory://asset/assets/xxx（或 dev 的 /asset/assets/xxx） */
  var charStats = window.__SIM_CHAR_STATS__ = { total: 0, local: 0, remote: 0 };
  function rewrite(path) {
    if (typeof path !== 'string') return path;
    if (path.slice(0, 8) === '/assets/') {
      if (path.indexOf('/assets/characters/') === 0) { charStats.total++; charStats.local++; }
      return cfg.assetBase + path.slice(8);
    }
    return path;
  }
  /* 立绘 URL 本地化：能对上 data/assets 里同名文件的就换本地，对不上就**保持原 URL**。
     原 URL 是 media.prts.wiki / torappu.prts.wiki 的线上地址，联网时正常显示；
     以前这里没有 else 分支，映射缺失的角色会被改写成不存在的本地路径 → 空白立绘。 */
  function rewriteChar(path) {
    var isPrts = typeof path === 'string' && /(?:^|\/\/)(?:media|torappu)\.prts\.wiki\//.test(path);
    if (!isPrts) return path;
    charStats.total++;
    var base = decodeURIComponent(path.split('/').pop()).replace(/\.png$/i, '').replace(/^Avg_/i, '');
    var rel = window.__SIM_CHAR_LOCAL__ && window.__SIM_CHAR_LOCAL__[base.toLowerCase()];
    if (rel) { charStats.local++; return cfg.assetBase + rel; }
    charStats.remote++;
    return path;
  }
  function csv(map) {
    var out = [];
    for (var k in map) {
      if (!Object.prototype.hasOwnProperty.call(map, k)) continue;
      out.push(k + ',' + rewriteChar(rewrite(map[k])));
    }
    return out.join(String.fromCharCode(10));
  }
  function fail(e) {
    var box = document.getElementById('ts_boot');
    if (!box) return;
    box.innerHTML = '<div><b>演出引擎启动失败</b><div class="err"></div></div>';
    box.querySelector('.err').textContent = String(e && e.stack || e);
    console.error('[host] boot failed', e);
  }

  var api = function (rel, kind) {
    return fetch(cfg.dataBase + rel, { cache: 'no-cache' }).then(function (r) {
      if (!r.ok) throw new Error((kind || '资源') + ' ' + r.status + ': ' + rel);
      return kind === 'text' ? r.text() : r.json();
    });
  };

  /* 无限 [CameraShake(duration=-1)] 是引擎每 33ms 随机 ±0.4px 晃 #sys_camera 的环境抖动，
     在游戏里能糊弄过去，在这个播放器里就是「画面一直在抖」。默认过滤掉，
     URL 加 ?shake=1 可以恢复原始演出。 */
  function stripEndlessShake(txt) {
    var q = new URLSearchParams(location.search);
    if (q.get('shake') === '1') return { txt: txt, dropped: 0 };
    var dropped = 0;
    var lines = txt.split('\n').map(function (line) {
      if (/^\s*\[camerashake\([^)]*duration\s*=\s*-\d/i.test(line)) { dropped++; return ''; }
      return line;
    });
    return { txt: lines.join('\n'), dropped: dropped };
  }

  /* canvas 立绘/整图：引擎的 backing store 是 0.75 倍的原图尺寸，zoom 再放大就糊。
     这里重写 support.drawChar / fun_draw_image，把 backing store 抬到设备像素
     （且不超过原图分辨率），CSS 尺寸保持不变。 */
  function installHiDpi() {
    var q = new URLSearchParams(location.search);
    var stats = window.__SIM_HQ__ = { char: 0, image: 0, k: 0, on: q.get('hq') !== '0' };
    var logical = new WeakMap();
    var lastCalls = [];            /* 每块 canvas 最近一次绘制参数，供运行时 A/B 重绘 */

    function zoomK() {
      var z = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--ts-scale')) || 1;
      var k = Math.max(1, z * (window.devicePixelRatio || 1));
      stats.k = Math.round(k * 1000) / 1000;
      return k;
    }

    function backingFor(w, h, img) {
      var k = zoomK();
      if (img.naturalWidth && w > 0) k = Math.min(k, img.naturalWidth / w);
      if (img.naturalHeight && h > 0) k = Math.min(k, img.naturalHeight / h);
      return Math.max(1, k);
    }

    function blackCover(ctx, bh, black) {
      if (!(black && black.length >= 2 && black[0] != null && black[1] != null)) return;
      var g = ctx.createLinearGradient(0, bh * black[0], 0, bh * black[1]);
      g.addColorStop(0, 'black');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = g;
      ctx.globalCompositeOperation = 'source-atop';
      ctx.fillRect(0, 0, ctx.canvas.width, bh * black[1]);
      ctx.globalCompositeOperation = 'source-over';
    }

    /* 引擎原版实现（不放大 backing store），A/B 对比和 hq=0 时用 */
    function legacyDraw(can, url, w, h, black) {
      var img = new Image();
      img.src = url;
      img.onload = function () {
        if (can.width != w || can.height != h) { can.width = w; can.height = h; }
        if (can.style.width) { can.style.width = ''; can.style.height = ''; }
        var ctx = can.getContext('2d');
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, w, h);
        if (ctx.globalCompositeOperation == 'source-atop') ctx.globalCompositeOperation = 'source-over';
        ctx.drawImage(this, 0, 0, w, h);
        blackCover(ctx, h, black);
      };
    }

    /* 高清实现：backing store 抬到设备像素（不超过原图），CSS 尺寸保持逻辑尺寸 */
    function hdpiDraw(can, url, w, h, black) {
      var prev = logical.get(can);
      /* 引擎有些调用点传的是 can.width/height（已被放大过），还原成逻辑尺寸 */
      if (prev && Math.abs(w - prev.w * prev.s) <= 1.5 && Math.abs(h - prev.h * prev.s) <= 1.5) {
        w = prev.w; h = prev.h;
      }
      var img = new Image();
      img.src = url;
      img.onload = function () {
        var s = backingFor(w, h, img);
        logical.set(can, { w: w, h: h, s: s });
        var bw = Math.max(1, Math.round(w * s)), bh = Math.max(1, Math.round(h * s));
        if (can.width !== bw || can.height !== bh) { can.width = bw; can.height = bh; }
        can.style.width = w + 'px';
        can.style.height = h + 'px';
        var ctx = can.getContext('2d');
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.globalCompositeOperation = 'source-over';
        ctx.clearRect(0, 0, bw, bh);
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(img, 0, 0, bw, bh);
        stats.char++;
        blackCover(ctx, bh, black);
      };
    }

    try {
      support.drawChar = function (can, url, w, h) {
        var black = Array.prototype.slice.call(arguments, 4);
        /* 先还原逻辑尺寸，再记录：A/B 重绘必须拿到逻辑值，不能是放大后的 attribute */
        var prev = logical.get(can);
        if (prev && Math.abs(w - prev.w * prev.s) <= 1.5 && Math.abs(h - prev.h * prev.s) <= 1.5) {
          w = prev.w; h = prev.h;
        }
        for (var i = 0; i < lastCalls.length; i++) {
          if (lastCalls[i].can === can) { lastCalls.splice(i, 1); break; }
        }
        lastCalls.push({ can: can, url: url, w: w, h: h, black: black });
        if (stats.on) hdpiDraw(can, url, w, h, black);
        else legacyDraw(can, url, w, h, black);
      };
    } catch (e) { console.error('[host] drawChar patch failed', e); }

    /* 同一帧状态下 A/B：__SIM_AB__(false) 退回引擎原版绘制，__SIM_AB__(true) 再高清重绘 */
    window.__SIM_AB__ = function (on) {
      stats.on = !!on;
      for (var i = 0; i < lastCalls.length; i++) {
        var c = lastCalls[i];
        if (on) { logical.delete(c.can); hdpiDraw(c.can, c.url, c.w, c.h, c.black); }
        else legacyDraw(c.can, c.url, c.w, c.h, c.black);
      }
      return stats;
    };

    try {
      /* [gridbg]/[largebg]/[largeimg]：同一个 canvas 上按格子贴多张图 */
      window.fun_draw_image = function (can, url, w, h, x, y) {
        var img = new Image();
        img.src = url;
        img.onload = function () {
          var meta = logical.get(can);
          if (!meta) {
            meta = { w: can.width || 960, h: can.height || 540, s: Math.max(1, zoomK()) };
            logical.set(can, meta);
            can.width = Math.round(meta.w * meta.s);
            can.height = Math.round(meta.h * meta.s);
            can.style.width = meta.w + 'px';
            can.style.height = meta.h + 'px';
          }
          var ctx = can.getContext('2d');
          ctx.setTransform(meta.s, 0, 0, meta.s, 0, 0);
          ctx.clearRect(x, y, w, h);
          ctx.imageSmoothingEnabled = true;
          ctx.imageSmoothingQuality = 'high';
          ctx.drawImage(img, x, y, w, h);
          stats.image++;
        };
      };
    } catch (e) { console.error('[host] drawImage patch failed', e); }
    console.log('[host] hidpi canvases on, K =', zoomK());
  }

  window.__SIM_READY__ = (async function () {
    var scene = cfg.scene;
    if (!scene) throw new Error('缺少 ?scene=<sceneId>');
    step('读取数据表 sim-data.json …');
    var pack = await api('sim/sim-data.json', 'json');
    /* PRTS 立绘 URL 能对上本地镜像的就换本地（断网也要有立绘） */
    var charLocal = {};
    try {
      /* 和 host.html 同目录（tstory://web/sim/ 或 /sim/），不走 data 根 */
      charLocal = await fetch('char-local.json', { cache: 'no-cache' }).then(function (r) {
        if (!r.ok) throw new Error('char-local.json ' + r.status);
        return r.json();
      });
    } catch (e) { console.warn('[host] char-local.json missing', e); }
    window.__SIM_CHAR_LOCAL__ = charLocal;
    step('读取章节剧本 …');
    var sceneJson = await api('library/scene/' + encodeURIComponent(scene) + '.json', 'json');
    var asset = '';
    var lines = sceneJson.lines || [];
    for (var i = 0; i < lines.length && !asset; i++) {
      asset = (lines[i].source && lines[i].source.asset) || '';
    }
    if (!asset) throw new Error('章节里找不到剧本 asset：' + scene);
    var txt = await api('story/' + asset + '.txt', 'text');

    var shake = stripEndlessShake(txt);
    if (shake.dropped) console.log('[host] 已过滤无限 [CameraShake]', shake.dropped, '处（?shake=1 可恢复）');
    setPre('txt', shake.txt);
    setPre('link', pack.link);
    setPre('char', csv(pack.char));
    setPre('back', csv(pack.back));
    console.log('[host] 立绘 URL：本地 ' + charStats.local + ' / 线上 ' + charStats.remote +
      '（char-local.json ' + Object.keys(charLocal).length + ' 条）');
    setPre('audio', pack.audio);
    setPre('override', '');
    window.__SIM_SCENE__ = scene;
    step('加载引擎脚本 …');
    /* 关键：引擎原来是一串 inline <script>，同一轮解析里执行，所以 RLQ 里
       $(document).ready(...) 的回调一定在所有脚本都定义完之后才跑。
       动态 append 的 <script> 每个各占一个 task，微任务会插进来，
       导致回调早于 system 定义 → 报 null.user。这里改成一次性取回源码、
       放在同一个同步块里顺序 eval，时序和 inline 完全一致。 */
    /* 引擎脚本是解析期执行的，错误不会进 Promise；先装个收集器 */
    (function () {
      var errs = window.__SIM_ERRS__ = [];
      window.addEventListener('error', function (e) {
        errs.push(String(e.message) + ' @' + (e.filename || '').split('/').pop() + ':' + e.lineno);
        console.error('[host] window error:', e.message, e.filename, e.lineno);
      });
    })();

    var codes = await Promise.all(Array.from({ length: cfg.engineCount }, function (_, i) {
      return fetch('engine-' + (i + 1) + '.js', { cache: 'no-cache' }).then(function (r) {
        if (!r.ok) throw new Error('引擎脚本 ' + r.status + ': engine-' + (i + 1) + '.js');
        return r.text();
      });
    }));
    /* 用「内联 <script> + textContent」而不是 eval：
       1) 顶级 let/const 会进全局词法环境，后续脚本能互相引用（eval 里会各自成域）
       2) 插入时同步执行，四段都在同一个 task 里跑完，$.
          ready 的微任务不会插到中间
       3) 某段抛错不影响后面的脚本（和 inline 一致） */
    for (var ci = 0; ci < codes.length; ci++) {
      var el = document.createElement('script');
      el.textContent = codes[ci];
      document.body.appendChild(el);
      step('引擎脚本 ' + (ci + 1) + '/' + codes.length + ' …');
    }

    /* 引擎平时靠长按 1s 触发预载，这里直接调（system 是顶层 var） */
    setTimeout(function () {
      try {
        if (window.system) {
          system.assetUrl = cfg.assetBase;
          system.sourceUrl = cfg.assetBase;
          if (system.preload && system.preload.start) system.preload.start();
        }
      } catch (e) { console.error('[host] preload start failed', e); }
    }, 300);

    installHiDpi();

    /* 引擎的 system.preload.init() 挂在 window.onload 里；我们的脚本是在
       window 已经 load 完之后才注入的，onload 不会再触发 —— 手动补一次，
       否则队列没有 complete 监听，预载永远不结束（卡在"页面载入中"）。
       ⚠ 必须「先摘再调」：浏览器自己的 load 事件有可能在我们之后才真正触发，
       那时 window.onload 已经是引擎那个函数，会被再调一遍 →
       init() 跑两遍 → 队列挂两个 complete 监听 → complete() 执行两次 →
       #button_auto / #sys_clicker 上的 click 监听全部翻倍（实测各 2 个），
       点一下「自动」：第一个监听打开，第二个监听立刻 fun_auto_stop()。
       实测这个坑在前端页面上表现为「自动模式点不开」。 */
    try {
      var onload = window.onload;
      window.onload = null;
      if (typeof onload === 'function') onload.call(window, { type: 'load' });
    } catch (e) { console.error('[host] manual onload failed', e); }

    /* ?debug=1：把 PreloadJS 队列进度打到 console（排查卡在哪一条） */
    if (new URLSearchParams(location.search).get('debug') === '1') {
      var probe = document.createElement('script');
        + "console.log('[host] datas_char npc329 =', JSON.stringify(hit));"
      probe.textContent = "setInterval(function(){try{"
        + "var q=(typeof queue!=='undefined')?queue:null;if(!q||!q.getItems)return;"
        + "var it=q.getItems(),done=0,wait=[],errs=[];"
        + "for(var i=0;i<it.length;i++){var o=it[i]||{};"
        + "if(o.loaded||o.complete)done++;else wait.push((o.src||'').split('/').slice(-2).join('/'));"
        + "if(o.error)errs.push((o.src||'').split('/').pop());}"
        + "console.log('[host] queue done',done,'/',it.length,'onComplete',!!(q.hasEventListener&&q.hasEventListener('complete')),'itemKeys',JSON.stringify(Object.keys(it[0]||{}).slice(0,10)),'errs',JSON.stringify((window.__SIM_ERRS__||[]).slice(0,4)));"
        + "}catch(e){console.log('[host] probe failed',e.message)}},1500);";
      document.body.appendChild(probe);
    }

    /* 引擎把预载异常塞进 system.error，这里打到 console 方便排查 */
    setTimeout(function () {
      try {
        if (window.system && system.error && system.error.stat) {
          console.error('[host] engine preload error:', system.error.type, system.error.info);
        }
      } catch (e) { /* noop */ }
    }, 1200);

    await loadScript('sim-voice.js');
    var dq = new URLSearchParams(location.search);
    if (dq.get('drive') || dq.get('selftest')) await loadScript('sim-voice-selftest.js');
    /* 播放控制条（进度/回退/倍速/快进）。放在配音之后：它要用 __SIM_VOICE__.setRate/seek */
    await loadScript('sim-ui.js');
    var boot = document.getElementById('ts_boot');
    if (boot) boot.remove();
    return { scene: scene, asset: asset, txtBytes: txt.length };
  })();
  window.__SIM_READY__.catch(fail);
})();
</script>
"""

FIT = """<script>
/* 舞台缩放：960×540 逻辑画布 → #ts_viewport（控制条上方的可用区）。
 * 只算一次（Electron 窗口尺寸可控）为主，resize 时重算但要防抖 + 值不变不写，
 * 避免 zoom 改变布局 → 触发 resize → 再改 zoom 的反馈环。
 * 注意：窗口高度里要扣掉控制条（#ts_bar）——量的是 viewport 而不是 innerHeight。 */
(function () {
  var q = new URLSearchParams(location.search);
  var one = q.get('noscale') === '1';
  var fixed = parseFloat(q.get('fixedzoom') || '0');
  var state = window.__SIM_FIT__ = { calls: 0, resizes: 0, writes: 0, lastK: null, fixed: fixed || null };
  function compute() {
    if (one) return 1;
    if (fixed) return fixed;
    var vp = document.getElementById('ts_viewport');
    var w = vp ? vp.clientWidth : window.innerWidth;
    var h = vp ? vp.clientHeight : window.innerHeight;
    return Math.min(w / 960, h / 540);
  }
  function apply() {
    state.calls++;
    var k = Math.round(compute() * 10000) / 10000;
    if (state.lastK === k) return;          /* 值没变就别写：写了就会重排 */
    state.lastK = k; state.writes++;
    document.documentElement.style.setProperty('--ts-scale', String(k));
  }
  if (!fixed) {
    addEventListener('resize', function () { state.resizes++; apply(); });
  }
  apply();
  /* 首帧之后再确认一次（字体/图片到位后 innerHeight 可能还没稳定） */
  setTimeout(apply, 400);
})();
</script>
"""

TAIL = "</body></html>\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    raw_path = pick_raw()
    print(f"raw: {raw_path}", flush=True)
    raw = raw_path.read_text(encoding="utf-8", errors="replace")
    body, scripts = extract(raw)
    print(f"骨架 {len(body)} 字符 / 内联脚本 {len(scripts)} 块", flush=True)
    if args.check:
        return

    OUT.mkdir(parents=True, exist_ok=True)

    # 静态资源
    for name in STATIC_FILES:
        src = OSS / name
        if not src.is_file():
            raise SystemExit(f"缺少 {src}")
        dst = OUT / name
        if name == "sim-voice.js":
            patch_voice(src, dst)
        elif not dst.is_file() or src.read_bytes() != dst.read_bytes():
            shutil.copy2(src, dst)
    for d in STATIC_DIRS:
        s = OSS / d
        if s.is_dir():
            shutil.copytree(s, OUT / d, dirs_exist_ok=True)

    # 播放控制条（源文件在 desktop/tools，不进 pipeline/oss）
    if not UI_SRC.is_file():
        raise SystemExit(f"缺少 {UI_SRC}")
    if not (OUT / "sim-ui.js").is_file() or (OUT / "sim-ui.js").read_bytes() != UI_SRC.read_bytes():
        shutil.copy2(UI_SRC, OUT / "sim-ui.js")
    print(f"控制条 {UI_SRC.name} → {OUT / 'sim-ui.js'}", flush=True)


    body = strip_scripts(body)
    body = blank_pres(body)
    body = inject_voice_button(body)

    # 引擎内联脚本 → 外链（保序）
    for i, s in enumerate(scripts, 1):
        (OUT / f"engine-{i}.js").write_text(s, encoding="utf-8")
    print(f"引擎脚本 {len(scripts)} 个 → engine-1..{len(scripts)}.js", flush=True)

    # PRTS 立绘 URL → 本地镜像：从 manifest 里所有 characters/*.png 建一张
    # 「URL 文件名(小写, 去 .png) -> 本地相对路径」表，宿主页 boot 时用它把
    # 仍然指向线上的立绘换成本地。**映射不到的保持线上 URL**（见 BOOTSTRAP.rewriteChar）。
    # （sim-data.json 自己已经优先写本地路径；这张表是给旧数据/混用数据兜底的）
    char_local = {}
    manifest_path = ROOT / "data" / "assets" / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")).get("assets") or {}
        for rel in manifest:
            if not rel.startswith("characters/"):
                continue
            base = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
            if base:
                char_local[base] = rel
    (OUT / "char-local.json").write_text(json.dumps(char_local, ensure_ascii=False),
                                         encoding="utf-8")
    print(f"立绘本地化映射 {len(char_local)} 条 -> char-local.json"
          f"（映射不到的立绘保留线上 URL）", flush=True)


    html = "".join([
        HEAD,
        CONFIG_SCRIPT % {"count": len(scripts)},
        '<script src="jquery.min.js"></script>\n',
        '<script src="krliov.toolbox.js"></script>\n',
        '<script src="preloadjs.min.js"></script>\n',
        '<div id="ts_viewport">\n',
        '<div id="sim_stage">\n', body, '\n</div>\n',
        '</div>\n',
        BAR_HTML,
        BOOTSTRAP,
        FIT,
        TAIL,
    ])
    (OUT / "host.html").write_text(html, encoding="utf-8")
    print(f"→ {OUT / 'host.html'} ({len(html)} 字符)", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
