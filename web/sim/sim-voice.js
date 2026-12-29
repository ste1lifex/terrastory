/* sim-voice.js —— 给 PRTS ScenarioSimulator 宿主页接本地 TTS 配音
 *
 * 约束：不改 simulator.js。本文件只做三件事：
 *   1. 读 ?audio=<sceneId>（或 build 时注入的 window.__SIM_SCENE__），
 *      fetch /audio/<sceneId>/index.json
 *   2. MutationObserver 盯 #dialog_output（+ #dialog_name），去抖后把渲染出来的
 *      HTML 剥成纯文本，与索引里的 text / tn 归一化比对
 *   3. new Audio('/audio/<sceneId>/' + item.file) 播放；一句一次，切句即停
 *
 * 用法：
 *   <script src="sim-voice.js"></script>
 *   页面 URL: sim-host.html?audio=ak_activities_act53side_level_act53side_08_end
 *   可选参数：voice=off 初始关闭；rms=1 打开电平淡入（HUD 显示实时 dB）
 */
(function (global) {
    'use strict';

    /* ---------------------------------------------------------------- 配置 */
    var MIN_CHARS = 3;          /* 打字机途中：少于这么多字符不判定（前缀太容易撞） */
    var MIN_CHARS_FINAL = 1;    /* 单字须等整句稳定，并且只接受精确匹配 */
    var DEBOUNCE_MS = 100;      /* 打字机合并窗口：30ms/字，100ms 内合并成一次 */
    var STABLE_MS = 320;        /* 最后一次 DOM 变化后多久算「整句稳定」 */
    var GIVE_UP_MS = 2500;      /* 一句超过这么久还没判出来，就记未命中 */
    var FUZZY_MIN = 8;          /* 模糊匹配最少公共前缀长度 */
    var HEADLESS = 0;

    /* 归一化时要扔掉的标点（中英混排） */
    var PUNCT = /[。，、；：？！…‥—–·「」『』【】（）()《》〈〉“”‘’"'`.,;:!?\/\\[\]{}<>~\-_+=*&^%$#@|]/g;

    /* 宿主/引擎自己往 dialog_output 里写的状态文案，不算台词 */
    var STATUS_TEXTS = [
        '正在载入资源', '资源加载完毕', '页面已加载完毕', '剧情模拟已结束',
        '剧情模拟已重置', '部分数据预载入异常', '数据载入异常', '正在载入',
        '剧情模拟器已被全局停用', '该页面的剧情模拟器已被停用'
    ];

    /* ---------------------------------------------------------------- 工具 */
    function log() {
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[voice]');
        try { console.log.apply(console, a); } catch (e) { }
    }
    function dbg() {                    /* 只打一条，不刷屏 */
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[voice]');
        try { console.debug.apply(console, a); } catch (e) { }
    }
    function warn() {
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[voice]');
        try { console.warn.apply(console, a); } catch (e) { }
    }

    /* 把引擎渲染出来的 HTML / 索引里的原文，都压成同一个形状：
     * 去 <br/>、去标签、去字面量 \n、去空白、去标点、小写。
     * 比对只看「字」，标点/换行差异一律忽略。 */
    function normalize(s) {
        if (s == null) return '';
        var t = String(s);
        t = t.replace(/\\n/g, '');                    /* 字面量反斜杠 n（引擎会翻成 <br/>） */
        t = t.replace(/<br\s*\/?>/gi, '');
        t = t.replace(/<[^>]*>/g, '');                /* <color=> <font> <b> </> 之类 */
        t = t.replace(/&nbsp;/gi, ' ')
            .replace(/&lt;/gi, '<')
            .replace(/&gt;/gi, '>')
            .replace(/&quot;/gi, '"')
            .replace(/&#39;/gi, "'")
            .replace(/&amp;/gi, '&');
        t = t.replace(/[\s\u3000\u00a0\u200b-\u200f\uFEFF]/g, '');
        t = t.replace(PUNCT, '');
        return t.toLowerCase();
    }

    function lcp(a, b) {                /* 最长公共前缀长度 */
        var n = Math.min(a.length, b.length), i = 0;
        while (i < n && a.charCodeAt(i) === b.charCodeAt(i)) i++;
        return i;
    }

    function isStatus(shown) {
        for (var i = 0; i < STATUS_TEXTS.length; i++) {
            if (shown.indexOf(normalize(STATUS_TEXTS[i])) === 0) return true;
        }
        return false;
    }

    function el(id) { return document.getElementById(id); }

    /* ---------------------------------------------------------------- 状态 */
    var state = {
        sceneId: '', enabled: true, index: null, items: [], meta: null,
        ready: false, failed: false,
        epoch: null, cur: null, audio: null,
        lastI: -1,
        rate: 1,                  /* 播放倍速（由 sim-ui.js 的 setRate 设置） */
        timers: {},
        stats: {
            epochs: 0, sentences: 0, hits: 0, misses: 0,
            ignored: 0, errors: 0, blockedAutoplay: 0, rearmed: 0, seeks: 0, byMode: {}
        },
        trace: [],                 /* 逐句记录，验收用 */
        opts: { rms: false, audioWait: true }
    };
    var MAX_TRACE = 500;

    function trace(row) {
        row.t = (state.trace.length ? state.trace[state.trace.length - 1].t : 0) + 0;
        row.at = Date.now();
        state.trace.push(row);
        if (state.trace.length > MAX_TRACE) state.trace.shift();
        return row;
    }

    /* ---------------------------------------------------------------- HUD */
    var hudBox = null;
    function hudBuild() {
        if (hudBox) return hudBox;
        /* 优先复用控制条里预留的那一格（和台词同一行、灰色） */
        hudBox = document.getElementById('sim_voice_hud');
        if (hudBox) return hudBox;
        var bottom = document.getElementById('ts_bar') ? 78 : 10;
        hudBox = document.createElement('div');
        hudBox.id = 'sim_voice_hud';
        hudBox.setAttribute('style', [
            'position:fixed', 'left:12px', 'bottom:' + bottom + 'px', 'z-index:99',
            'max-width:1240px', 'padding:2px 8px',
            'background:rgba(0,0,0,.55)', 'color:#7c7c7c',
            'font:11px/1.35 Consolas,Menlo,monospace', 'white-space:nowrap',
            'overflow:hidden', 'text-overflow:ellipsis',
            'pointer-events:none', 'text-shadow:0 0 2px #000'
        ].join(';'));
        if (new URLSearchParams(global.location.search).get('hud') === '0') hudBox.style.display = 'none';
        document.body.appendChild(hudBox);
        return hudBox;
    }

    function pct(a, b) { return b ? Math.round(a * 100 / b) + '%' : '-'; }

    function hud() {
        var box = hudBuild();
        var s = state.stats;
        var lines = [];
        lines.push('配音 ' + (state.enabled ? '开' : '关') +
            ' · ' + shortScene() +
            ' · 命中 ' + s.hits + '/' + s.sentences + ' (' + pct(s.hits, s.sentences) + ')' +
            (state.trace.length && state.trace[state.trace.length - 1].miss ? '' : ''));
        var c = state.cur;
        if (c) {
            var cur = '本句 i=' + c.i + ' [' + (c.speaker || '?') + ' → ' + (c.voice || '?') + ']' +
                ' idx=' + c.idx + ' wav=' + c.file;
            lines.push(cur);
        } else if (state.ready) {
            lines.push('本句 未命中');
        }
        if (state.audio && state.audio.duration) {
            var at = state.audio.currentTime || 0, du = state.audio.duration || 0;
            var line = '▶ ' + at.toFixed(2) + 's / ' + du.toFixed(2) + 's' +
                (state.audio.paused ? ' [已停]' : ' [播放中]');
            /* duration 兜底会把 Infinity/NaN 藏起来，这里把原生值单独亮出来：
             * 原生是 Infinity 说明协议响应还是缺 Content-Length/Range（Bug 2 的验收点） */
            var nat = nativeDuration(state.audio);
            if (nat !== null) line += ' native=' + String(nat);
            if (state.stats.rearmed) line += ' 等配音×' + state.stats.rearmed;
            if (state.meterDb != null) line += '  level=' + state.meterDb.toFixed(1) + 'dB';
            lines.push(line);
        } else if (state.ready) {
            lines.push('▶ -');
        }
        if (state.selftestTitle) lines.push(state.selftestTitle);
        box.textContent = lines.join('  ·  ');   /* 单行：竖线不再换行 */
    }

    function shortScene() {
        var s = state.sceneId || '(无)';
        var m = s.match(/act\d+side|act\d+|main_\w+|st\d+/);
        return m ? m[0] : s.slice(-24);
    }

    /* ---------------------------------------------------------------- 索引 */
    function loadIndex() {
        var url = (global.__SIM_AUDIO_BASE__ || '/audio/') + encodeURI(state.sceneId) + '/index.json';
        log('loading index', url);
        fetch(url, { cache: 'no-cache' }).then(function (r) {
            if (!r.ok) throw new Error('HTTP ' + r.status + ' ' + url);
            return r.json();
        }).then(function (data) {
            var items = (data.items || []).filter(function (it) { return it && it.file; });
            items.sort(function (a, b) { return (a.i || 0) - (b.i || 0); });
            items.forEach(function (it, k) {
                it._screen = global.__SIM_SCREEN__ && global.__SIM_SCREEN__.get(it.key);
                it.idx = k;                                   /* index 里的第几条 */
                it._n = normalize(it.text);
                it._t = it.tn ? normalize(it.tn) : it._n;
            });
            state.meta = data;
            state.items = items;
            state.index = data;
            state.ready = true;
            log('index ready: ' + items.length + ' 句, totalDur=' + data.totalDur +
                's, voices=' + JSON.stringify(countBy(items, 'voice')));
            hud();
            runHook('index');
        }).catch(function (err) {
            state.failed = true;
            warn('配音索引加载失败，配音关闭：', err && err.message ? err.message : err);
            state.enabled = false;
            state.selftestTitle = '索引加载失败：' + (err && err.message ? err.message : err);
            applyToggle();
        });
    }

    function countBy(arr, key) {
        var o = {};
        arr.forEach(function (x) { var k = x[key] || '?'; o[k] = (o[k] || 0) + 1; });
        return o;
    }

    /* ---------------------------------------------------------------- 匹配 */
    function candidatesFor(shown) {
        var out = [], seen = {};
        for (var k = 0; k < state.items.length; k++) {
            var it = state.items[k];
            if (!it._screen && it._n && it._n.lastIndexOf(shown, 0) === 0) { out.push(it); seen[k] = 1; }
        }
        for (var j = 0; j < state.items.length; j++) {
            var it2 = state.items[j];
            if (seen[j]) continue;
            if (!it2._screen && it2._t && it2._t.lastIndexOf(shown, 0) === 0) out.push(it2);
        }
        return out;
    }

    function seqCmp(a, b) { return (a.i || 0) - (b.i || 0); }

    /* 同一句文本可能在 scene 里出现多次：优先「游标之后最近的一条」，
     * 因为剧情是往前走的，这样重复句/同名呼喊不会串到后面去。 */
    function preferSeq(cands) {
        var after = cands.filter(function (c) { return (c.i || 0) > state.lastI; });
        if (after.length) { after.sort(seqCmp); return after[0]; }
        var before = cands.slice().sort(seqCmp);
        return before[before.length - 1];
    }

    function fuzzy(shown) {
        var best = null, bestL = 0, second = 0;
        for (var k = 0; k < state.items.length; k++) {
            var it = state.items[k];
            if (it._screen) continue;
            var l = Math.max(lcp(shown, it._n), lcp(shown, it._t));
            if (l > bestL) { second = bestL; bestL = l; best = it; }
            else if (l > second) second = l;
        }
        if (!best) return null;
        if (bestL < FUZZY_MIN) return null;
        if (bestL < shown.length * 0.7) return null;      /* 显示的长得多，不可信 */
        if (bestL - second < 2) return null;              /* 第二候选咬得太近，等 */
        return { item: best, by: 'fuzzy' };
    }

    /* 核心判定：shown = 归一化后的「当前屏幕上的台词」（打字机过程中是前缀） */
    function decide(shown, nameN, final) {
        var need = final ? MIN_CHARS_FINAL : MIN_CHARS;
        if (!shown || shown.length < need) return null;
        var cands = candidatesFor(shown);
        if (shown.length === 1) {
            // 「好」不能抢走「好久不见」的首字，也不能用长句的 WAV 代替单字。
            var full = normalize(engineNow());
            if (full && full !== shown) return null;
            var singles = cands.filter(function (c) {
                return (c._n === shown || c._t === shown) &&
                    (!nameN || !normalize(c.speaker) || normalize(c.speaker) === nameN);
            });
            if (!singles.length) return null;
            var named = singles.filter(function (c) { return normalize(c.speaker) === nameN; });
            return { item: preferSeq(named.length ? named : singles), by: 'single' };
        }
        if (cands.length) {
            var exact = cands.filter(function (c) {
                return c._n === shown || c._t === shown;
            });
            if (exact.length === 1) return { item: exact[0], by: 'exact' };
            if (exact.length > 1) {
                var sameSpeaker = exact.filter(function (c) { return normalize(c.speaker) === nameN; });
                return { item: preferSeq(sameSpeaker.length ? sameSpeaker : exact), by: 'exact*' };
            }
            if (cands.length === 1) return { item: cands[0], by: 'prefix' };
            /* 多候选：先看说话人，再看剧情顺序 */
            if (nameN) {
                var byName = cands.filter(function (c) { return normalize(c.speaker) === nameN; });
                if (byName.length === 1) return { item: byName[0], by: 'prefix+name' };
            }
            var forward = cands.filter(function (c) { return (c.i || 0) > state.lastI; });
            if (forward.length === 1) return { item: forward[0], by: 'prefix+seq' };
            return null;                                  /* 等更多字 */
        }
        return fuzzy(shown);
    }

    /* ---------------------------------------------------------------- 播放 */
    var ctx = null, analyser = null, srcNode = null, meterRAF = 0;

    function setupMeter() {
        if (!state.opts.rms) return;
        try {
            var AC = global.AudioContext || global.webkitAudioContext;
            if (!AC) return;
            ctx = new AC();
            analyser = ctx.createAnalyser();
            analyser.fftSize = 2048;
            if (ctx.state === 'suspended') ctx.resume();
            loopMeter();
            log('RMS meter on');
        } catch (e) { warn('RMS meter 初始化失败（忽略）', e && e.message); }
    }

    function loopMeter() {
        if (meterRAF) return;
        var buf = new Uint8Array(2048);
        var tick = function () {
            meterRAF = requestAnimationFrame(tick);
            if (!analyser || !state.audio || state.audio.paused) { state.meterDb = null; return; }
            analyser.getByteTimeDomainData(buf);
            var sum = 0;
            for (var i = 0; i < buf.length; i++) { var v = (buf[i] - 128) / 128; sum += v * v; }
            var rms = Math.sqrt(sum / buf.length);
            state.meterDb = 20 * Math.log10(Math.max(rms, 1e-6));
        };
        tick();
    }

    function attachMeter(a) {
        if (!state.opts.rms || !ctx || !analyser) return;
        try {
            if (!srcNode) {
                srcNode = ctx.createMediaElementSource(a);
                srcNode.connect(analyser);
                analyser.connect(ctx.destination);
            } else {
                srcNode.mediaElement = a;
            }
            if (ctx.state === 'suspended') ctx.resume();
        } catch (e) { warn('media element 接分析器失败（忽略）', e && e.message); }
    }

    /* ------------------------------------------------------------ 引擎桥 */
    /* 引擎（engine-4.js 的 txt_stop）在「一句打完」时这样决定等多久：
     *
     *   let obj = $("#dialog_audio");
     *   if (system.stats.theater)      ms = delay.common;
     *   else if (obj.length > 0) { let voice = obj[0];
     *                              ms = (voice.duration - voice.currentTime) * 1000; }
     *   else                           ms = txt.now.length * delay.per + delay.common;
     *
     * 我们的 TTS 是 new Audio(url) 出来的游离元素：没 id、也不在文档里，
     * $("#dialog_audio") 永远是空的 → 自动模式只能按「1500ms + 50ms/字」估时，
     * 长句必然在配音没播完时就跳下一句。这里把正在播的元素挂进 #sys_audio 并编号
     * dialog_audio，让引擎按真实配音剩余时长推进。
     *
     * 配套三件事，少一件都会崩或者修不好：
     *   1. dispose()：引擎 txt_click() 里有 document.getElementById("dialog_audio").dispose()，
     *      HTMLAudioElement 本身没有这个方法（toolbox 给原型挂过一个，但别依赖它）
     *   2. 停句先摘 id 再 pause：引擎读 (duration - currentTime)，停掉之后再读会得到 0 毫秒
     *   3. duration 兜底：协议响应缺 Content-Length/不支持 Range 时原生 duration 是
     *      Infinity/NaN。Infinity → 引擎算出的等待是 Infinity（永不推进）；
     *      NaN → timer.create 直接 return false（连计时器都没有）。命中瞬间元数据
     *      基本还没加载（NaN），所以用 index.json 里 soundfile 量出来的 dur 兜底，
     *      原生值可用时仍然优先原生（见 getter）。
     */
    var ENGINE_AUDIO_ID = 'dialog_audio';

    /* 直接拿原型上的 getter，绕开我们自己挂的兜底 duration */
    var nativeDurGetter = (function () {
        try {
            var d = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'duration');
            if (d && typeof d.get === 'function') return d.get;
        } catch (e) { }
        return null;
    })();

    function nativeDuration(a) {
        if (!a) return null;
        try {
            return nativeDurGetter ? nativeDurGetter.call(a) : a.duration;
        } catch (e) { return null; }
    }

    function effectiveDuration(a) {
        if (!a) return 0;
        try {
            var v = a.duration;                     /* 可能被兜底 getter 接管 */
            if (typeof v === 'number' && isFinite(v) && v > 0) return v;
        } catch (e) { }
        return 0;
    }

    /* 挂 id + duration 兜底 + dispose，并挪进 #sys_audio（引擎用 $("#dialog_audio") 选） */
    function attachToEngine(a, item) {
        if (!state.opts.audioWait) return;           /* ?dlgaudio=0：退回修前行为，对照用 */
        var fallback = +item.dur > 0 ? +item.dur
            : Math.max(0.8, String(item.text || item.tn || '').length * 0.22);
        try {
            Object.defineProperty(a, 'duration', {
                configurable: true,
                enumerable: false,
                get: function () {
                    var n = nativeDuration(a);
                    return (typeof n === 'number' && isFinite(n) && n > 0) ? n : fallback;
                }
            });
        } catch (e) { warn('duration 兜底失败（忽略）', e && e.message); }

        /* 引擎点一下就会调 dispose()；不挂就会抛异常，把「点击推进」整条链断掉 */
        a.dispose = function () {
            try { a.pause(); a.currentTime = 0; } catch (e) { }
            try { a.removeAttribute('id'); } catch (e) { }
            try { a.remove(); } catch (e) { }
            if (state.audio === a) { state.audio = null; hud(); }
            dbg('engine disposed dialog_audio');
        };

        try {
            a.id = ENGINE_AUDIO_ID;
            var box = el('sys_audio');
            if (box && a.parentNode !== box) box.appendChild(a);
        } catch (e) { warn('挂 dialog_audio 失败（忽略）', e && e.message); }
    }

    /* 从引擎视野里撤掉：先摘 id 再动播放状态，别让引擎读到「已经停掉」的音频 */
    function detachFromEngine(a) {
        if (!a) return;
        try { if (a.id === ENGINE_AUDIO_ID) a.removeAttribute('id'); } catch (e) { }
        try { if (a.parentNode) a.parentNode.removeChild(a); } catch (e) { }
    }

    /* 引擎的「txt」计时器如果已经按字数估时排好了，重排成配音的真实剩余时长。
     *   - 还在打字（dynamic 计时器在）→ 不用管：引擎收尾时自己会读到我们挂的元素
     *   - 引擎此刻没在等（没有 txt 计时器）→ 也不硬塞，免得凭空多推进一次
     * 注意 timer.clear 的第二个参数是「清除时顺手执行回调」：必须留空，
     * 否则旧回调会立刻 txt_next()，等于又把句子跳了。 */
    function rearmEngineTimer() {
        var a = state.audio;
        if (!a || !state.opts.audioWait) return false;
        try {
            var t = global.timer, sys = global.system;
            if (!t || typeof t.create !== 'function' || typeof t.hasTimer !== 'function') return false;
            if (!sys || !sys.stats) return false;
            if (t.hasTimer('dynamic')) return false;          /* 打字机还没打完 */
            if (!t.hasTimer('txt')) return false;             /* 引擎没在等，别硬塞 */
            var rem = (effectiveDuration(a) - (a.currentTime || 0)) * 1000 / (a.playbackRate || 1);
            if (!(rem > 0) || !isFinite(rem)) return false;
            t.clear('txt');
            t.create('txt', function () {
                if (t.hasTimer('auto')) { try { global.txt_next(); } catch (e) { } }
            }, Math.max(650, rem + 140));
            state.stats.rearmed++;
            dbg('rearm txt timer ->', Math.round(rem), 'ms');
            return true;
        } catch (e) { warn('重排引擎计时器失败（忽略）', e && e.message); return false; }
    }

    function stopAudio(why) {
        var a = state.audio;
        if (!a) return;
        detachFromEngine(a);
        try { a.pause(); a.currentTime = 0; } catch (e) { }
        try { if (a.src) { a.removeAttribute('src'); a.load(); } } catch (e) { }
        state.audio = null;
        dbg('stop audio', why || '');
    }

    /* ---------------------------------------------------------------- 播放控制钩子 */
    /* 进度条跳转后用：停掉当前配音、把「顺序游标」挪到目标行之前，再强制判两次。
     * DOM 是被引擎同步重放出来的，MutationObserver 不一定会再触发 —— 光靠它
     * 会漏掉「跳过去正好是同一句文本」的情况，所以这里主动 observe()。
     * lineIndex < 0 = 只停声、别重播（拖动开始 / 重放过程中）。 */
    function seek(lineIndex) {
        stopAudio('seek');
        clearTimeout(state.timers.seek);
        clearTimeout(state.timers.seek2);
        state.epoch = null;                  /* 强制下一句重新开 epoch（同一句也会重播） */
        state.cur = null;
        state.stats.seeks++;
        if (lineIndex == null || lineIndex < 0) { state.lastI = -1; hud(); return; }
        /* preferSeq 挑「游标之后最近的一条」，所以落在目标行前一行 */
        state.lastI = Math.max(-1, (lineIndex | 0) - 1);
        state.timers.seek = setTimeout(function () { observe('seek'); }, 60);
        state.timers.seek2 = setTimeout(function () { observe('stable'); }, 420);
        dbg('seek ->', lineIndex, 'lastI =', state.lastI);
        hud();
    }

    /* 倍速：只动配音，引擎节奏由 sim-ui.js 的计时器改写负责。
     * Chromium 的 preservesPitch 默认 true（变速不变调），这里显式写一遍留痕。 */
    function setRate(r) {
        r = +r;
        if (!isFinite(r) || r <= 0) r = 1;
        state.rate = r;
        var list = [];
        if (state.audio) list.push(state.audio);
        var el = document.getElementById(ENGINE_AUDIO_ID);
        if (el && list.indexOf(el) === -1) list.push(el);
        for (var i = 0; i < list.length; i++) {
            try { list[i].preservesPitch = true; } catch (e) { }
            try { list[i].playbackRate = r; } catch (e) { }
        }
        dbg('rate ->', r);
    }

    function play(item) {
        stopAudio('switch');
        var url = (global.__SIM_AUDIO_BASE__ || '/audio/') + encodeURI(state.sceneId) + '/' + item.file;
        var a;
        try { a = new Audio(url); } catch (e) {
            state.stats.errors++;
            warn('new Audio 失败', item.file, e && e.message);
            return null;
        }
        a.__tsDub = true;
        a.preload = 'auto';
        a.volume = 1;
        /* 倍速：变速不变调（preservesPitch 默认就是 true，显式写一遍） */
        try { a.preservesPitch = true; a.playbackRate = state.rate || 1; } catch (e) { }
        a.onerror = function () {
            state.stats.errors++;
            dbg('音频加载失败', item.file, a.error && a.error.code);
        };
        /* 播完就立刻撤 id：下一句的 txt_stop 会读 $("#dialog_audio")，
         * 读到一个「已经播完、currentTime == duration」的旧元素会算出 0 毫秒 → 连环跳句 */
        a.onended = function () { detachFromEngine(a); hud(); };
        state.audio = a;
        attachToEngine(a, item);                     /* 先挂上，再开播 */
        attachMeter(a);
        // 浏览器排队解码的时间不能从台词长度中扣。
        a.addEventListener('playing', function () {
            if (state.audio === a) rearmEngineTimer();
        });
        var p = a.play();
        if (p && p.then) {
            p.then(function () { dbg('playing', item.file, a.duration || '?'); })
                .catch(function (err) {
                    state.stats.blockedAutoplay++;
                    var msg = (err && err.name) || String(err);
                    if (state.stats.blockedAutoplay <= 2) {
                        dbg('play() 被浏览器拦下（等一次用户手势后重试）', msg);
                    }
                    if (msg === 'NotAllowedError') {
                        onceGesture(function () { if (state.cur === item) { a.play().catch(function () { }); } });
                    }
                });
        }
        /* 打字机已经结束时，引擎的等待已经按字数估时排好了 → 按配音剩余时长重排 */
        rearmEngineTimer();
        return a;
    }

    function onceGesture(cb) {
        var done = false;
        var fire = function () {
            if (done) return; done = true;
            document.removeEventListener('pointerdown', fire, true);
            document.removeEventListener('keydown', fire, true);
            cb();
        };
        document.addEventListener('pointerdown', fire, true);
        document.addEventListener('keydown', fire, true);
    }

    /* ---------------------------------------------------------------- 逐句 */
    function dialogEl() { return el('dialog_output'); }
    function nameEl() { return el('dialog_name'); }

    /* 引擎内部状态（只读、全部 try/catch）：system.txt.now 是「本句完整 HTML」，
     * 每换一句就会被整体替换 —— 拿它当换句指纹比纯文本可靠得多。 */
    function engineNow() {
        try {
            var s = global.system;
            if (s && s.txt && typeof s.txt.now === 'string') return s.txt.now;
        } catch (e) { }
        return null;
    }

    function continues(ep, shown) {
        if (!ep) return false;
        if (!ep.shown.length) return true;
        return shown.length >= ep.shown.length && shown.lastIndexOf(ep.shown, 0) === 0;
    }

    function newEpoch(shown, raw, nowRaw, why) {
        var ep = {
            shown: '', raw: '', nowRaw: nowRaw,
            startedAt: Date.now(), resolved: false, miss: false, why: why,
            name: ''
        };
        state.epoch = ep;
        state.stats.epochs++;
        if (state.cur) state.cur = null;          /* 上一句的 HUD 记录清掉 */
        return ep;
    }

    function pin(item, by) {
        var ep = state.epoch;
        ep.resolved = true;
        ep.by = by;
        ep.playedIndex = global.system && global.system.txt && global.system.txt.index;
        state.stats.hits++;
        state.stats.byMode[by] = (state.stats.byMode[by] || 0) + 1;
        state.lastI = item.i || 0;
        state.cur = item;
        var a = play(item);
        log('hit i=' + item.i + ' idx=' + item.idx + ' by=' + by +
            ' speaker=' + item.speaker + ' voice=' + item.voice +
            ' wav=' + item.file + ' dur=' + item.dur +
            ' shown="' + ep.shown + '"');
        trace({
            kind: 'hit', i: item.i, idx: item.idx, by: by, file: item.file,
            speaker: item.speaker, voice: item.voice, dur: item.dur,
            text: item.text, shown: ep.shown
        });
        hud();
        runHook(ep);
    }

    function giveUp(why) {
        var ep = state.epoch;
        if (!ep || ep.resolved) return;
        ep.resolved = true;
        ep.miss = true;
        if (ep.sentence) {
            state.stats.misses++;
            dbg('no match (' + why + ') shown="' + ep.shown + '"');
            trace({ kind: 'miss', reason: why, shown: ep.shown, raw: ep.raw.slice(0, 120) });
        }
        hud();
        runHook(ep);
    }

    function observe(why) {
        if (!state.enabled || !state.ready) return;
        var d = dialogEl();
        if (!d) return;
        var raw = d.textContent || '';
        var shown = normalize(raw);
        var nameN = normalize(nameEl() ? (nameEl().textContent || '') : '');
        var nowRaw = engineNow();

        var ep = state.epoch;
        var changedNow = ep && nowRaw != null && ep.nowRaw != null && nowRaw !== ep.nowRaw;
        var fresh = !ep || !continues(ep, shown);
        // 连续两次“嗯？”可能连标点、说话人都相同。引擎确实前进了才重新匹配。
        if (ep && ep.by === 'single' && why === 'stable' && typeof ep.playedIndex === 'number' &&
                global.system && global.system.txt && global.system.txt.index !== ep.playedIndex) fresh = true;
        /* 换句判定：引擎「整句 HTML」变了 或 屏幕文字不是上一句的延长 */
        if (fresh || changedNow) {
            if (ep && !ep.resolved) giveUp('switched');
            ep = newEpoch(shown, raw, nowRaw, why);
            ep.name = nameN;
        }
        if (shown.length > ep.shown.length) { ep.shown = shown; ep.raw = raw; }

        if (!ep.shown.length) return;
        if (isStatus(ep.shown)) {                  /* 引擎/宿主的提示文案，不是台词 */
            ep.resolved = true;
            ep.sentence = false;
            if (!ep._ignored) { ep._ignored = true; state.stats.ignored++; }
            return;
        }
        if (ep.resolved) return;

        /* 打字机可能在首字后暂停。已知整句还没写完时保留本轮匹配。 */
        if (ep.shown.length === 1 && normalize(nowRaw).length > 1) return;
        ep.sentence = ep.shown.length >= (why === 'stable' ? MIN_CHARS_FINAL : MIN_CHARS);
        if (!ep.sentence) {
            /* 打字机刚吐了几个字：还不够判，继续等（千万别在这判定"结束"，
             * 否则整句就永远匹配不上了）。整句稳定后仍然这么短才放弃。 */
            if (why === 'stable') { ep.resolved = true; ep.miss = true; state.stats.ignored++; }
            hud();
            return;
        }

        var r = decide(ep.shown, nameN, why === 'stable');
        if (r) { pin(r.item, r.by); return; }
        if (why === 'stable') giveUp('stable');
        else hud();
    }

    /* ---------------------------------------------------------------- 钩子 */
    var hooks = [];
    function runHook(ep) {
        for (var i = 0; i < hooks.length; i++) {
            try { hooks[i](state, ep); } catch (e) { }
        }
    }

    /* ---------------------------------------------------------------- 观察 */
    // Sticker 的 multi 模式在同一 span 里追加文字，只取刚出现的一段。
    // 用引擎动态节点和整句比对，避免动画重绘、名字标签和旧段落重复触发。
    function watchScreen() {
        var root = el('sys_subtitle');
        if (!root) return;
        var previous = new WeakMap();
        state.screenObserver = new MutationObserver(function () {
            if (!state.enabled || !state.ready) return;
            var txt = global.system && global.system.txt;
            var node = txt && txt.dynamic;
            if (!node || node.parentElement !== root) return;
            var now = normalize(txt.now);
            if (!now || normalize(node.textContent) !== now) return;
            var prior = previous.get(node) || '';
            if (prior === now) return;
            previous.set(node, now);
            var shown = now.startsWith(prior) ? now.slice(prior.length) : now;
            var candidates = state.items.filter(function (it) {
                return it._screen === 'screen' && (it._n === shown || it._t === shown);
            });
            if (!shown || !candidates.length) return;
            var item = preferSeq(candidates);
            var ep = newEpoch(shown, item.text, txt.now, 'screen');
            ep.shown = shown;
            ep.raw = item.text;
            ep.sentence = true;
            pin(item, 'screen');
        });
        state.screenObserver.observe(root, { childList: true, characterData: true, subtree: true });
    }

    function startWatch() {
        var d = dialogEl();
        if (!d) { setTimeout(startWatch, 200); return false; }
        var obs = new MutationObserver(function () {
            clearTimeout(state.timers.deb);
            state.timers.deb = setTimeout(function () { observe('debounce'); }, DEBOUNCE_MS);
            clearTimeout(state.timers.stable);
            state.timers.stable = setTimeout(function () { observe('stable'); }, STABLE_MS);
        });
        obs.observe(d, { childList: true, characterData: true, subtree: true });
        state.obs = obs;
        watchScreen();

        var n = nameEl();
        if (n) {
            var obsN = new MutationObserver(function () {
                clearTimeout(state.timers.name);
                state.timers.name = setTimeout(function () { observe('name'); }, DEBOUNCE_MS);
            });
            obsN.observe(n, { childList: true, characterData: true, subtree: true });
            state.obsName = obsN;
        }
        /* 兜底：一直没稳定的句子到点放弃 */
        state.timers.sweep = setInterval(function () {
            var ep = state.epoch;
            if (ep && !ep.resolved && ep.sentence && Date.now() - ep.startedAt > GIVE_UP_MS) {
                giveUp('timeout');
            }
        }, 500);
        /* HUD 刷新（播放进度） */
        state.timers.hud = setInterval(function () {
            var a = state.audio;
            if (!a) return;
            /* 播完（或被打断）就撤 id：别让下一句的 txt_stop 读到 currentTime==duration 的旧元素 */
            if (a.ended) detachFromEngine(a);
            hud();
        }, 400);
        log('watching #dialog_output');
        return true;
    }

    /* ---------------------------------------------------------------- 开关 */
    function applyToggle() {
        var b = el('button_voice');
        if (b) {
            b.classList.toggle('off', !state.enabled);
            b.setAttribute('data-on', state.enabled ? '1' : '0');
            b.textContent = state.enabled ? '配音:开' : '配音:关';
        }
        if (!state.enabled) stopAudio('toggle-off');
        hud();
    }

    function toggle(on) {
        state.enabled = (on == null) ? !state.enabled : !!on;
        log('配音', state.enabled ? '开' : '关');
        if (state.enabled && !state.ready && !state.failed) loadIndex();
        applyToggle();
    }

    function bindButton() {
        var b = el('button_voice');
        if (!b) { setTimeout(bindButton, 300); return; }
        b.addEventListener('click', function (ev) {
            ev.preventDefault(); ev.stopPropagation();
            toggle();
        });
        applyToggle();
    }

    /* ---------------------------------------------------------------- 启动 */
    function readOpts() {
        var q = new URLSearchParams(global.location.search || '');
        var scene = q.get('audio') || q.get('scene') || '';
        if (!scene) scene = global.__SIM_SCENE__ || '';
        state.sceneId = scene;
        state.opts.rms = q.get('rms') === '1';
        /* ?dlgaudio=0：不把音频挂成 #dialog_audio（= 修前的行为），给 A/B 对照用 */
        state.opts.audioWait = q.get('dlgaudio') !== '0';
        state.headless = q.get('headless') === '1';
        if (q.get('voice') === 'off') state.enabled = false;
    }

    function api() {
        return {
            state: state,
            toggle: toggle,
            refresh: function () { hud(); },
            onEpoch: function (fn) { hooks.push(fn); },
            normalize: normalize,
            /* 播放控制条（sim-ui.js）用的两个钩子 */
            seek: seek,
            setRate: setRate,
            rate: function () { return state.rate; },
            summary: function () {
                var s = state.stats;
                return {
                    sceneId: state.sceneId,
                    indexItems: state.items.length,
                    ready: state.ready,
                    enabled: state.enabled,
                    epochs: s.epochs,
                    sentences: s.sentences,
                    hits: s.hits,
                    misses: s.misses,
                    hitRate: s.sentences ? +(s.hits / s.sentences).toFixed(3) : null,
                    ignored: s.ignored,
                    errors: s.errors,
                    blockedAutoplay: s.blockedAutoplay,
                    byMode: s.byMode,
                    rearmed: s.rearmed,
                    seeks: s.seeks,
                    rate: state.rate,
                    audioWait: state.opts.audioWait,
                    rows: state.trace.map(function (r) {
                        return r.kind === 'hit'
                            ? { kind: 'hit', i: r.i, idx: r.idx, by: r.by, file: r.file, speaker: r.speaker, voice: r.voice }
                            : { kind: 'miss', reason: r.reason, shown: (r.shown || '').slice(0, 40) };
                    })
                };
            },
            lastHit: function () {
                for (var i = state.trace.length - 1; i >= 0; i--) if (state.trace[i].kind === 'hit') return state.trace[i];
                return null;
            }
        };
    }

    /* 宿主页几何自检：?geo=1 时把关键节点的 rect / computed 打到控制台。
     * （浏览器里没法 eval，只能靠页面自己报数） */
    function geoDump(tag) {
        var ids = ['sim_stage', 'sys_fullscreen', 'sys_offset', 'sys_main', 'sys_dialog',
            'dialog_output', 'dialog_name', 'button_auto', 'button_reset', 'button_voice'];
        ids.forEach(function (id) {
            var e = el(id);
            if (!e) { log('[geo]', tag, id, 'MISSING'); return; }
            var r = e.getBoundingClientRect();
            var s = global.getComputedStyle(e);
            log('[geo]', tag, id,
                'rect=' + [r.x | 0, r.y | 0, r.width | 0, r.height | 0].join(','),
                'css=' + s.width + 'x' + s.height,
                'pos=' + s.position, 'disp=' + s.display, 'z=' + s.zIndex,
                'tf=' + (s.transform || 'none'), 'fs=' + s.fontSize,
                'col=' + s.color, 'ov=' + s.overflow,
                'vis=' + s.visibility, 'op=' + s.opacity);
        });
        ['sys_back', 'sys_char', 'sys_camera', 'sys_masker'].forEach(function (id) {
            var host = el(id);
            if (!host) return;
            var kids = host.children;
            for (var i = 0; i < kids.length && i < 4; i++) {
                var k = kids[i];
                var r = k.getBoundingClientRect();
                var s = global.getComputedStyle(k);
                log('[geo]', tag, id + '>' + (k.id || k.className || k.tagName) + '[' + i + ']',
                    'rect=' + [r.x | 0, r.y | 0, r.width | 0, r.height | 0].join(','),
                    'css=' + s.width + 'x' + s.height,
                    'pos=' + s.position, 'tf=' + (s.transform || 'none'),
                    'bg=' + (s.backgroundImage || '').slice(0, 40) +
                    ' bgsz=' + s.backgroundSize);
            }
        });
        log('[geo]', tag, 'scale=' + global.getComputedStyle(document.documentElement)
            .getPropertyValue('--ts-scale'));
        if (document.elementsFromPoint) {
            log('[geo]', tag, 'view=' + global.innerWidth + 'x' + global.innerHeight +
                ' dpr=' + global.devicePixelRatio +
                ' client=' + document.documentElement.clientWidth + 'x' +
                document.documentElement.clientHeight +
                ' scroll=' + global.scrollX + ',' + global.scrollY);
            [[100, 400], [150, 400], [165, 400], [1115, 400], [1125, 400],
             [10, 400], [200, 60], [640, 30], [640, 50], [640, 770],
             [700, 300], [640, 700]].forEach(function (p) {
                var list = document.elementsFromPoint(p[0], p[1]) || [];
                log('[geo]', tag, 'at(' + p + ')',
                    list.slice(0, 5).map(function (e) {
                        return (e.id || e.className || e.tagName).toString().slice(0, 24);
                    }).join(' < '));
            });
        }
    }

    function boot() {
        readOpts();
        global.__SIM_VOICE__ = api();
        if (new URLSearchParams(global.location.search).get('geo') === '1') {
            [3000, 6000, 9000, 12000, 15000, 18000].forEach(function (ms) {
                setTimeout(function () { geoDump('t+' + (ms / 1000) + 's'); }, ms);
            });
        }
        if (new URLSearchParams(global.location.search).get('voice') === 'none') {
            state.enabled = false;
            var button = el('button_voice');
            if (button) button.style.display = 'none';
            hudBuild().style.display = 'none';
            return;
        }
        if (!state.sceneId) {
            log('没有 ?audio=<sceneId>，配音模块待机（按钮不显示）');
            hudBuild().textContent = '配音 未配置（URL 加 ?audio=<sceneId>）';
            return;
        }
        setupMeter();
        bindButton();
        startWatch();
        if (state.enabled) loadIndex();
        else { state.selftestTitle = '初始关闭'; hud(); }
        /* sentence 计数：只有真正算台词的 epoch 才进分母 */
        hooks.push(function (st, ep) {
            if (!ep) return;
            if (ep._counted) return;
            if (!ep.sentence) return;
            ep._counted = true;
            st.stats.sentences++;
            hud();
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})(window);
