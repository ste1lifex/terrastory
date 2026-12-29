/* sim-ui.js —— 演出播放控制条：进度 / 回退 / 前进 / 倍速 / 快进 / 暂停 / 快捷键
 *
 * 宿主页（web/sim/host.html）底部那条控制条的**行为**全在这里，页面里的
 * #ts_bar / #ts_viewport 版式由 desktop/tools/build_sim_host.py 生成。
 * 本文件是源文件，构建时原样复制成 web/sim/sim-ui.js（和 sim-voice.js 一个待遇）。
 *
 * 设计约束：**不改引擎**（pipeline/oss/Widget_ScenarioSimulator.raw）。
 * 全部用运行时改写实现：
 *
 *   1) 倍速：包 window.timer.create —— 只缩放引擎的两个「节奏」计时器
 *        dynamic（打字机，每字一帧） / txt（打完后等多久推下一句）
 *      引擎其它计时器（skip 蓄力、auto 闪烁、动画）一律不动。
 *      改速率时把在跑的计时器按「已过多少 1x 引擎时间」重排，不会跳句。
 *      配音的 audio.playbackRate 由 sim-voice.js 的 setRate() 跟着改。
 *
 *   2) 回退/前进：把 system.txt.index 挪到目标行，然后**用引擎自己的 skip 态
 *      极快重放**（flag.skip = wait_trigger + timer.setFake('auto')），
 *      靠沿途命令自己重建背景/立绘/音乐，比手写画面快照可靠。
 *        回退：fun_setting('reset') 清画面 → index=0 → 重放到目标
 *        前进：保留已累积的画面 → index 原样 → 重放到目标
 *      重放期间定时器被我们接管成 1ms，timer_dialog 被改写成一帧满字，
 *      所以 100 行大约 0.3~1s。落点是「目标行之后的第一句台词」。
 *
 *   3) 快进：按住按钮 = 引擎的 skip 机制（fun_skip_start/stop），
 *      只是把蓄力（1.5s / 150 帧）直接顶到差一帧触发，按下去立刻开始跳。
 *
 *   4) 暂停：清掉引擎的 dynamic/txt 计时器 + 暂停当前配音，记下剩余进度；
 *      继续时按剩余时间重排（打字机从中断处接着打）。
 *
 * 快捷键：← / → 前后一句，空格 暂停/继续，[ / ] 减速/加速，Esc 退出快进。
 */
(function (global) {
    'use strict';

    var q = new URLSearchParams(global.location.search || '');
    if (q.get('ui') === '0') return;                 /* ?ui=0：关掉控制条（A/B 对照） */

    /* ---------------------------------------------------------------- 常量 */
    var RATES = [0.5, 1, 1.5, 2, 3];
    var WAIT_TRIGGER = 150;      /* 引擎 skip 蓄满阈值（见 fun_skip_start） */
    var RATE_KEY = 'ts.sim.rate';
    var POLL_MS = 120;
    var SETTLE_IDS = ['sys_back', 'sys_char', 'sys_image', 'sys_masker',
        'sys_item', 'sys_cutin', 'sys_subtitle'];

    /* ---------------------------------------------------------------- 工具 */
    function now() {
        return (global.performance && global.performance.now) ? global.performance.now() : Date.now();
    }
    function byId(id) { return global.document.getElementById(id); }
    function log() {
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[sim-ui]');
        try { console.log.apply(console, a); } catch (e) { }
    }
    function warn() {
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[sim-ui]');
        try { console.warn.apply(console, a); } catch (e) { }
    }
    function clamp(n, lo, hi) { return n < lo ? lo : (n > hi ? hi : n); }

    var _setTimeout = global.setTimeout;     /* 我们自己的定时器用原生（避免被 fun_delay 跟踪机制算进去） */
    var _clearTimeout = global.clearTimeout;
    function later(fn, ms) { return _setTimeout.call(global, fn, ms); }

    /* ---------------------------------------------------------------- 状态 */
    var S = {
        installed: false,
        rate: clampRate(parseFloat(q.get('rate')) || storedRate() || 1),
        paused: false,
        ff: false,
        dragging: false,
        dragTarget: -1,
        replay: null,                    /* 重放状态机，见 seekTo() */
        hold: null,                      /* 暂停时记住的「还剩多少 1x 引擎时间」 */
        swallowClick: false,             /* 暂停时那一下点击只用来继续，不推剧情 */
        lastScheduled: null,             /* 最近一次被缩放的计时器，验收用 */
        stats: {
            seeks: 0, replays: 0, replayMs: [], ffStarts: 0, rateChanges: 0,
            dynCreates: 0, txtCreates: 0, pauses: 0
        },
        trace: []
    };
    var MAX_TRACE = 200;

    function trace(o) {
        o.at = Math.round(now());
        S.trace.push(o);
        if (S.trace.length > MAX_TRACE) S.trace.shift();
        return o;
    }

    function clampRate(r) {
        if (!isFinite(r) || r <= 0) return 1;
        var best = RATES[0], d = 1e9;
        for (var i = 0; i < RATES.length; i++) {
            var dd = Math.abs(RATES[i] - r);
            if (dd < d) { d = dd; best = RATES[i]; }
        }
        return best;
    }
    function storedRate() {
        try { return parseFloat(global.localStorage.getItem(RATE_KEY) || ''); } catch (e) { return NaN; }
    }
    function rememberRate(r) {
        try { global.localStorage.setItem(RATE_KEY, String(r)); } catch (e) { }
    }

    /* ---------------------------------------------------------------- 引擎句柄 */
    var T = null, SYS = null, D = null;       /* timer / system / data */
    var _create = null, _clear = null, _clearAll = null;
    var _txtNext = null, _txtStop = null, _timerDialog = null, _funDelay = null;
    var REG = {};                             /* 受管计时器：name -> {base,at,interval,fn} */
    var blockTimers = [];                     /* fun_delay 里那些 setTimeout（重放前要清掉） */
    var inBlockDelay = 0;

    function engineReady() {
        try {
            return !!(global.system && global.system.txt && global.timer &&
                global.data && global.data.txt && global.data.txt.length);
        } catch (e) { return false; }
    }
    function lineCount() {
        try {
            return (SYS && SYS.txt && SYS.txt.max) || (D && D.txt ? D.txt.length : 0);
        } catch (e) { return 0; }
    }
    function curIndex() {
        try { return SYS.txt.index | 0; } catch (e) { return 0; }
    }

    /* ---------------------------------------------------------------- 计时器改写 */
    /* 引擎时间 → 墙上时间：除以倍速。1ms 以下会被浏览器夹到 4ms，
     * 所以下限 1（skip 态本来就是 1ms/字，别再往下压）。 */
    function scaleMs(ms, rate) {
        if (!(ms > 0)) return ms;
        var v = ms / (rate || 1);
        return v < 1 ? 1 : v;
    }

    function isReplay() { return !!(S.replay && S.replay.on); }

    function installTimerHooks() {
        _create = T.create;
        _clear = T.clear;
        _clearAll = T.clearAll;

        T.create = function (name, fn, ms, interval) {
            var managed = (name === 'dynamic' || name === 'txt');
            if (!managed) return _create.call(T, name, fn, ms, interval);

            var base = +ms;
            if (!isFinite(base)) base = 0;
            if (isReplay()) {
                if (name === 'dynamic') {
                    /* 刚分析完一句台词：记下落点，然后一帧满字 */
                    var line = curIndex();
                    if (!S.replay.landed && line >= S.replay.target) {
                        S.replay.landed = true;
                        S.replay.landedLine = line;
                    }
                    S.stats.dynCreates++;
                    var r1 = _create.call(T, name, fn, 1, true);
                    if (r1) REG[name] = { base: 1, at: now(), interval: true, fn: fn };
                    return r1;
                }
                /* 落点那句不要「等下一句」，其余的推进等待压到 1ms */
                if (S.replay.landed) {
                    later(function () { finishReplay('landed'); }, 0);
                    return false;
                }
                S.stats.txtCreates++;
                var r2 = _create.call(T, name, fn, 1, false);
                if (r2) REG[name] = { base: 1, at: now(), interval: false, fn: fn };
                return r2;
            }

            if (S.paused) {
                /* 暂停期间不排：等继续时按剩余时间补 */
                REG[name] = { base: base, at: now(), interval: !!interval, fn: fn, held: true };
                return false;
            }
            if (name === 'dynamic') S.stats.dynCreates++;
            else S.stats.txtCreates++;
            if (S.ff) {
                /* 快进：引擎 skip 态本该 0 等待，但挂着的配音会把它顶成好几秒，
                 * 这里统一压到 1ms，快进才是真快进 */
                var rf = _create.call(T, name, fn, 1, interval);
                if (rf) REG[name] = { base: 1, at: now(), interval: !!interval, fn: fn };
                return rf;
            }
            var scaled = scaleMs(base, S.rate);
            var r = _create.call(T, name, fn, scaled, interval);
            if (r) {
                REG[name] = { base: base, at: now(), interval: !!interval, fn: fn };
                S.lastScheduled = { name: name, base: base, scaled: Math.round(scaled * 100) / 100, at: Math.round(now()) };
            }
            return r;
        };

        T.clear = function (name, run) {
            if (name && REG[name]) delete REG[name];
            return _clear.call(T, name, run);
        };

        T.clearAll = function () {
            REG = {};
            return _clearAll.call(T);
        };
    }

    /* fun_delay("block", t) 里的 setTimeout：重放/落地时清掉，免得多推一句。
     * 顺带把「命令自带的停顿」也按倍速缩放（[Delay] / [Blocker] / 转场 block），
     * 不然 2x 只快了打字机和配音，剧情里的 [Delay(time=1.5)] 还是 1.5 秒。 */
    function installDelayHook() {
        _funDelay = global.fun_delay;
        if (typeof _funDelay === 'function') {
            global.fun_delay = function (key, keyTime, keyType) {
                if (arguments.length >= 2 && typeof keyTime === 'number' && isFinite(keyTime) &&
                    S.rate !== 1 && keyTime > 0 && !isReplay()) {
                    var scaled = keyTime / S.rate;
                    if (scaled < 0.02) scaled = 0.02;          /* 0.02s(20ms) 兜底，别让转场瞬间跳完 */
                    arguments[1] = scaled;
                }
                inBlockDelay++;
                try { return _funDelay.apply(this, arguments); }
                finally { inBlockDelay--; }
            };
        }
        var rawSet = global.setTimeout;
        global.setTimeout = function (fn, ms) {
            var id = rawSet.call(global, fn, ms);
            if (inBlockDelay > 0 && typeof fn === 'function') {
                blockTimers.push(id);
                if (blockTimers.length > 400) blockTimers.shift();
            }
            return id;
        };
    }
    function cancelBlockTimers() {
        for (var i = 0; i < blockTimers.length; i++) {
            try { global.clearTimeout(blockTimers[i]); } catch (e) { }
        }
        blockTimers.length = 0;
    }

    /* 打字机：重放时一帧满字（省掉逐字 DOM 写），正常时原样 */
    function installDialogHook() {
        _timerDialog = global.timer_dialog;
        _txtStop = global.txt_stop;
        if (typeof _timerDialog === 'function' && typeof _txtStop === 'function') {
            global.timer_dialog = function () {
                if (!isReplay()) return _timerDialog.apply(this, arguments);
                try {
                    var txt = SYS.txt;
                    txt.now_index = txt.now.length;
                    txt.now_temp = txt.now;
                    if (txt.dynamic) txt.dynamic.innerHTML = txt.now;
                } catch (e) { }
                return _txtStop.call(global);
            };
        }
    }

    /* fadeToExit 是引擎里「淡出后删元素」的唯一入口（$.prototype.fadeToExit）。
     * 重放时它会踩一个坑：脚本先 [charslot] 清场、几毫秒后又在同一个 slot 里重建，
     * 此时旧的 slot 元素还在淡出（142~320ms），jQuery 按 id 选到的是旧的，
     * 新立绘画布被塞进一个马上就被 remove() 的容器里 —— 结果就是「重放完没立绘」。
     * 重放期间直接同步删除（重放不需要过渡），重建时 id 就不会撞上。 */
    var _fadeToExit = null;
    function installFadeHook() {
        var JQ = global.jQuery;
        if (!JQ || !JQ.prototype || typeof JQ.prototype.fadeToExit !== 'function') return;
        _fadeToExit = JQ.prototype.fadeToExit;
        if (_fadeToExit.__simui) return;
        var wrapped = function () {
            if (isReplay()) return this.remove();      /* 立刻消失，别和后面重建的同 id 元素抢 */
            return _fadeToExit.apply(this, arguments);
        };
        wrapped.__simui = true;
        JQ.prototype.fadeToExit = wrapped;
    }

    /* 选择只属于本次播放。重建时沿用走过的路线，直接拖回选项则留给玩家重选。 */
    var decisions = new Map(), waitingAt = -1, seekReset = false;
    function bindDecisions(menu) {
        menu.addEventListener('click', function (ev) {
            var op = ev.target.closest('.decision_style');
            if (waitingAt < 0 || !op || op.parentElement !== menu) return;
            var line = waitingAt, value = op.getAttribute('d-value');
            waitingAt = -1;                     /* 引擎的点击处理会同步进入下一道选择 */
            if (decisions.has(line) && decisions.get(line) !== value) {
                decisions.forEach(function (_, n) { if (n > line) decisions.delete(n); });
            }
            decisions.set(line, value);
            paintNote();
        }, true);

        var setting = global.fun_setting;
        global.fun_setting = function (key) {
            if (key === 'reset') {
                waitingAt = -1;
                if (!seekReset) {
                    decisions.clear();
                    if (isReplay()) finishReplay('reset');
                }
                /* 引擎 reset 不清理 Predicate 跳过状态，回退可能漏掉前面的选项。 */
                SYS.decision.mode = false;
                SYS.decision.select = 1;
            }
            return setting.apply(this, arguments);
        };
    }

    function onDecision(menu, line) {
        waitingAt = line;
        if (!isReplay()) { paintProgress(true); return; }
        if (line < S.replay.target && decisions.has(line)) {
            var saved = decisions.get(line);
            for (var i = 0; i < menu.children.length; i++) {
                var op = menu.children[i];
                if (op.getAttribute('d-value') === saved) {
                    op.click();                 /* 让引擎更新历史、恢复响应和处理分支 */
                    return;
                }
            }
        }
        finishReplay('decision');
    }

    /* txt_next：重放时别让引擎「走到底 → 自动 reset」，落点也在这一层兜底 */
    function installNextHook() {
        _txtNext = global.txt_next;
        if (typeof _txtNext !== 'function') return;
        var menu = byId('sys_decision');
        if (menu) bindDecisions(menu);
        global.txt_next = function () {
            if (waitingAt >= 0) return;
            var line = curIndex();
            if (isReplay() && line >= SYS.txt.max) { finishReplay('eof'); return; }
            var result = _txtNext.apply(this, arguments);
            /* 只处理引擎实际挂起的选择，未命中的 Predicate 也会经过 Decision 行。 */
            if (menu && !SYS.stats.click && SYS.flag.respond > 0 && curIndex() === line + 1 &&
                /^\[\s*decision\s*\(/i.test(D.txt[line]) && menu.firstElementChild) {
                onDecision(menu, line);
            }
            return result;
        };
    }

    /* ---------------------------------------------------------------- 配音 */
    function voiceApi() { return global.__SIM_VOICE__ || null; }
    function voiceCall(fn, arg) {
        var v = voiceApi();
        if (!v || typeof v[fn] !== 'function') return false;
        try { v[fn](arg); return true; } catch (e) { warn('voice.' + fn + ' 失败', e && e.message); return false; }
    }
    function dialogAudio() {
        try { return byId('dialog_audio'); } catch (e) { return null; }
    }

    /* ---------------------------------------------------------------- 倍速 */
    function setRate(r, opts) {
        r = clampRate(r);
        if (r === S.rate && !(opts && opts.force)) { paintRate(); return S.rate; }
        var old = S.rate;
        S.rate = r;
        S.stats.rateChanges++;
        rememberRate(r);
        rearmForRate(old, r);
        voiceCall('setRate', r);
        var a = dialogAudio();
        if (a) { try { a.playbackRate = r; } catch (e) { } }
        paintRate();
        trace({ ev: 'rate', from: old, to: r });
        log('倍速', old + 'x →', r + 'x');
        return r;
    }

    /* 把在跑的引擎计时器按「已消耗多少 1x 引擎时间」重排 */
    function rearmForRate(oldRate, newRate) {
        if (!T || isReplay() || S.paused) return;
        var dyn = REG['dynamic'], txt = REG['txt'];
        if (dyn && T.hasTimer('dynamic')) {
            try { _clear.call(T, 'dynamic'); } catch (e) { }
            delete REG['dynamic'];
            var ms = scaleMs(dyn.base, newRate);
            var rd = _create.call(T, 'dynamic', dyn.fn, ms, true);
            if (rd) REG['dynamic'] = { base: dyn.base, at: now(), interval: true, fn: dyn.fn };
        }
        if (txt && T.hasTimer('txt')) {
            var elapsedWall = now() - txt.at;              /* 墙上毫秒 */
            var elapsedSrc = elapsedWall * (oldRate || 1); /* 换回 1x 引擎毫秒 */
            var remainSrc = txt.base - elapsedSrc;
            if (remainSrc < 0) remainSrc = 0;
            try { _clear.call(T, 'txt'); } catch (e) { }
            delete REG['txt'];
            var ms2 = scaleMs(remainSrc, newRate);
            var rt = _create.call(T, 'txt', txt.fn, ms2, false);
            if (rt) REG['txt'] = { base: remainSrc, at: now(), interval: false, fn: txt.fn };
            S.lastScheduled = { name: 'txt', base: Math.round(remainSrc), scaled: Math.round(ms2 * 100) / 100, at: Math.round(now()) };
        }
    }

    /* ---------------------------------------------------------------- 暂停/继续 */
    function pause() {
        if (!engineReady() || S.paused || isReplay()) return false;
        var dyn = REG['dynamic'], txt = REG['txt'];
        var hold = null;
        if (dyn) hold = { kind: 'dynamic', fn: dyn.fn, base: dyn.base };
        else if (txt) {
            var elapsedSrc = (now() - txt.at) * (S.rate || 1);
            hold = { kind: 'txt', fn: txt.fn, base: Math.max(0, txt.base - elapsedSrc) };
        }
        if (dyn) { try { _clear.call(T, 'dynamic'); } catch (e) { } }
        if (txt) { try { _clear.call(T, 'txt'); } catch (e) { } }
        delete REG['dynamic']; delete REG['txt'];
        if (!hold) return false;                       /* 引擎本来就在等点击，没什么可暂停 */
        var a = dialogAudio();
        if (a && !a.paused) {
            try { a.pause(); hold.audio = a; } catch (e) { }
        }
        S.hold = hold;
        S.paused = true;
        S.stats.pauses++;
        paintPlay(); paintRate();
        trace({ ev: 'pause', kind: hold.kind, base: Math.round(hold.base) });
        return true;
    }

    function resume() {
        if (!S.paused) return false;
        S.paused = false;
        var h = S.hold;
        S.hold = null;
        paintPlay();
        if (!h) return true;
        var a = h.audio;
        if (a) { try { a.play(); } catch (e) { } }
        if (h.kind === 'dynamic') {
            /* 打字机：timer_dialog 用 txt.now_index 接着打，不会重头来 */
            try { T.create('dynamic', h.fn, h.base, true); } catch (e) { }
        } else {
            var ms = h.base;
            if (a && !a.ended && isFinite(a.duration) && a.duration > 0) {
                ms = Math.max(150, (a.duration - (a.currentTime || 0)) * 1000);
            }
            try {
                T.create('txt', h.fn, ms, false);
            } catch (e) { }
        }
        trace({ ev: 'resume', kind: h.kind });
        return true;
    }

    function togglePause() {
        if (S.paused) return resume();
        return pause();
    }

    /* ---------------------------------------------------------------- 画面/进度 */
    function settleVisuals() {
        if (!global.jQuery) return;
        for (var i = 0; i < SETTLE_IDS.length; i++) {
            var box = byId(SETTLE_IDS[i]);
            if (!box) continue;
            try { global.jQuery(box).children().stop(true, true); } catch (e) { }
        }
    }

    var lastPaint = { idx: -1, max: -1 };
    function paintProgress(force) {
        var max = lineCount();
        var idx = curIndex();
        if (!force && S.dragging) return;
        if (!force && idx === lastPaint.idx && max === lastPaint.max) return;
        lastPaint.idx = idx; lastPaint.max = max;
        var f = max > 1 ? (idx / max) * 100 : 0;
        f = clamp(f, 0, 100);
        var fill = byId('ts_fill'), thumb = byId('ts_thumb'), cnt = byId('ts_count');
        if (fill) fill.style.width = f.toFixed(2) + '%';
        if (thumb) thumb.style.left = f.toFixed(2) + '%';
        if (cnt) cnt.textContent = idx + ' / ' + max;
        if (!S.dragging) paintNote();
    }

    function paintNote(text) {
        var n = byId('ts_note');
        if (!n) return;
        if (text != null) { n.textContent = text; return; }
        if (waitingAt >= 0) { n.textContent = '请先选择剧情走向，再继续播放或向前跳转。'; return; }
        if (isReplay()) {
            var r = S.replay;
            n.textContent = '重放中 → 第 ' + r.target + ' 行（' + (r.backward ? '回退重建画面' : '前进') +
                '，已到 ' + curIndex() + '）';
            return;
        }
        var max = lineCount();
        var idx = curIndex();
        var show = idx > 0 ? idx - 1 : 0;
        if (!max) { n.textContent = '等待演出数据…'; return; }
        n.textContent = '第 ' + show + ' 行 · ' + lineLabel(show);
    }

    /* data.txt 的原始行 → 人能看的短标签 */
    function lineLabel(n) {
        var raw = '';
        try { raw = (D.txt && D.txt[n] != null) ? String(D.txt[n]) : ''; } catch (e) { }
        var s = raw.trim();
        if (!s) return '（空行）';
        if (s.charAt(0) === '[') {
            var e = s.indexOf(']');
            var head = e > 0 ? s.slice(1, e) : s.slice(1);
            var rest = e > 0 ? s.slice(e + 1).trim() : '';
            var nm = head.match(/^\s*name\s*=\s*"([^"]*)"/i) || head.match(/^\s*name\s*=\s*([^,\s]*)/i);
            if (nm) return '「' + nm[1] + '」' + rest;
            var cmd = head.split('(')[0];
            return '[' + cmd + ']' + (rest ? ' ' + rest : '');
        }
        return s;
    }

    function kindOf(n) {
        var raw = '';
        try { raw = (D.txt && D.txt[n] != null) ? String(D.txt[n]) : ''; } catch (e) { }
        var s = raw.trim();
        if (!s || s.slice(0, 2) === '//') return 'skip';
        if (s.charAt(0) !== '[') return 'say';
        var m = s.match(/^\[\s*([^\]\s(]*)\s*\(/);
        if (m) return m[1].toLowerCase() === 'animtext' ? 'say' : 'cmd';
        var e = s.indexOf(']');
        var inner = e > 0 ? s.slice(1, e) : s.slice(1);
        if (/^\s*name\s*=/i.test(inner)) return 'say';
        return 'cmd';
    }

    function findSay(from, dir) {
        var max = lineCount();
        for (var i = from; i >= 0 && i < max; i += dir) {
            if (kindOf(i) === 'say') return i;
        }
        return -1;
    }

    /* ---------------------------------------------------------------- 跳转（回退/前进） */
    /* 落点语义：目标行之后（含）的第一句台词。这样拖到「第 N 行」看到的是周围那句，
     * 拖到台词中间也是从这句完整重播。 */
    function seekTo(target, opts) {
        opts = opts || {};
        if (!engineReady()) return false;
        var max = lineCount();
        if (!max) return false;
        target = clamp(target | 0, 0, max - 1);
        if (waitingAt >= 0 && target >= waitingAt) { paintProgress(true); return false; }

        if (isReplay()) {                    /* 重放中又拖动：直接改落点（不推倒重来） */
            S.replay.target = target;
            return true;
        }
        if (S.paused) { S.paused = false; S.hold = null; paintPlay(); }
        stopFF();

        var autoWasOn = false;
        try { autoWasOn = !!SYS.stats.auto; } catch (e) { }
        if (autoWasOn) { try { global.fun_auto_stop(); } catch (e) { } }

        var from = curIndex();
        /* 点击重置后直接拖动也要走 pre，清掉上次的回顾和选项记录。 */
        var backward = target < from || max <= 1 || SYS.txt.max === 0 || !SYS.stats.reset;
        S.replay = {
            on: true, target: target, from: from, backward: backward,
            t0: now(), landed: false, landedLine: null, autoWasOn: autoWasOn
        };
        S.stats.seeks++;

        /* 1) 清场：引擎计时器 + fun_delay 里那些待触发的 setTimeout */
        cancelBlockTimers();
        try { T.clearAll(); } catch (e) { }
        REG = {};

        /* 2) 画面起点 */
        try {
            if (backward) {
                seekReset = true;              /* 回退只清画面，不清玩家选过的答案 */
                try { global.fun_setting('reset'); } finally { seekReset = false; }
                var box = byId('sys_audio');
                if (box) box.innerHTML = '';           /* 引擎的淡出是异步的，重放时直接拔掉 */
                global.fun_setting('pre');             /* 立 max / stats.reset=true / 允许点击 */
            } else {
                /* 前进：保留已累积的画面，只把正在打的那句收干净 */
                try { if (T.hasTimer('dynamic')) T.clear('dynamic'); } catch (e) { }
            }
        } catch (e) { warn('重置画面失败', e && e.message); }

        /* 3) 此刻的配音先停掉（落点会重新起播） */
        voiceCall('seek', -1);

        startReplay();
        return true;
    }

    /* 进入 skip 重放：引擎自己的「跳过」态，一行一行往下走 */
    function startReplay() {
        var R = S.replay;
        if (!R) return;
        R.on = true;
        R.landed = false;
        R.landedLine = null;
        try {
            SYS.stats.reset = true;              /* fun_delay 的 0ms 回调靠它继续推 */
            SYS.stats.click = true;
            SYS.flag.skip = WAIT_TRIGGER;        /* 打字机 1ms/字、各种 wait 归零 */
            T.setFake('auto');                   /* txt 计时器到点就 txt_next */
        } catch (e) { warn('进入重放态失败', e && e.message); }
        trace({ ev: 'replay-start', target: R.target, from: R.from, backward: R.backward });
        try { global.txt_next(); } catch (e) { warn('重放首步失败', e && e.message); }
        if (S.replay !== R) return;             /* 首行就是选项或已到片尾 */
        /* 兜底超时按重放距离计算。回退从第 0 行重建，不能按前后行差估时。 */
        var rid = later(function () {
            if (isReplay() && S.replay === R) { finishReplay('stall'); }
        }, 1500 + Math.max(0, R.target - (R.backward ? 0 : R.from)) * 20);
        R.watchdog = rid;
    }

    function finishReplay(why) {
        var R = S.replay;
        if (!R || !R.on) return;
        R.on = false;
        S.replay = null;
        try { _clearTimeout.call(global, R.watchdog); } catch (e) { }
        cancelBlockTimers();
        try { T.clear('dynamic'); } catch (e) { }
        try { T.clear('txt'); } catch (e) { }
        try { if (T.isFake && T.isFake('auto')) T.removeFake('auto'); } catch (e) { }
        try { SYS.flag.skip = 0; } catch (e) { }
        var line = R.landedLine == null ? Math.max(0, curIndex() - 1) : R.landedLine;
        if (why === 'decision') {
            /* 保留 cmd_suspend，选完后由引擎自行恢复点击和自动播放。 */
            if (R.autoWasOn) SYS.stats.auto = true;
        } else if (why !== 'reset') {
            try { SYS.stats.reset = true; SYS.stats.click = true; } catch (e) { }
            try { T.create('click_block', function () { }, 120); } catch (e) { }
            try { global.fun_setting('cmd_open'); } catch (e) { }
        }
        settleVisuals();
        if (why !== 'decision' && why !== 'reset') {
            voiceCall('seek', line);             /* 让配音按落点那句重播/静默 */
            if (R.autoWasOn) armAutoAfterSeek();
        }

        S.stats.replays++;
        S.stats.replayMs.push(Math.round(now() - R.t0));
        trace({
            ev: 'replay-done', why: why, target: R.target, index: curIndex(),
            line: line, ms: Math.round(now() - R.t0)
        });
        log('跳转完成(' + why + ') 目标', R.target, '→ index', curIndex(),
            '落地句', line, Math.round(now() - R.t0) + 'ms');
        paintProgress(true);
    }

    /* 自动模式：跳转后接着自动跑（等这一句的配音播完再推） */
    function armAutoAfterSeek() {
        try {
            SYS.stats.auto = true;
            SYS.flag.auto = 1;
            T.clear('auto');
            T.create('auto', function () { try { global.timer_auto(); } catch (e) { } }, 400, true);
            var a = dialogAudio();
            var ms = (a && isFinite(a.duration) && a.duration > 0)
                ? Math.max(150, (a.duration - (a.currentTime || 0)) * 1000) : 900;
            /* 先排一个占位等待；配音真的起来后 sim-voice 的 rearmEngineTimer 会改成真实剩余时长 */
            T.create('txt', function () {
                if (T.hasTimer('auto')) { try { global.txt_next(); } catch (e) { } }
            }, ms, false);
            log('自动模式已恢复，等待', Math.round(ms), 'ms');
        } catch (e) { warn('恢复自动模式失败', e && e.message); }
    }

    /* ---------------------------------------------------------------- 快进 */
    /* 快进 = 引擎自己的 skip 态。两个坑要一起处理：
     *   1) txt_stop 里如果挂着 #dialog_audio，它会按配音剩余时长排等待 ——
     *      skip 态本来该是 0ms，被配音一顶就变成「一句一句等配音播完」，
     *      快进等于没快进。所以快进期间计时器统一压到 1ms，并且先把配音关了。
     *   2) 松手后要还原配音开关 + 让落点那句重新配一次音。 */
    function ffStart() {
        if (!engineReady() || S.ff) return false;
        if (isReplay()) return false;
        if (S.paused) resume();
        try {
            if (SYS.txt.max === 0) { try { global.fun_setting('pre'); } catch (e) { } }
            global.fun_skip_start();
            /* 引擎要「按住 1.5s（150 帧 × 10ms）」才触发，这里直接顶到差一帧 */
            if (T.hasTimer('skip')) SYS.flag.skip = WAIT_TRIGGER - 1;
            else { warn('引擎拒绝进入 skip（theater/respond/max=0）'); return false; }
        } catch (e) { warn('fun_skip_start 失败', e && e.message); return false; }
        /* 快进不配音：不然每句都会起一个 Audio，又立刻被下一句掐掉 */
        var v = voiceApi();
        S.ffVoiceWasOn = !!(v && v.state && v.state.enabled);
        if (S.ffVoiceWasOn) voiceCall('toggle', false);
        S.ff = true;
        S.stats.ffStarts++;
        var b = byId('ts_ff');
        if (b) b.classList.add('on');
        trace({ ev: 'ff-start', index: curIndex() });
        return true;
    }

    function stopFF() {
        if (!S.ff) return false;
        S.ff = false;
        try { global.fun_skip_stop(); } catch (e) { }
        try {
            SYS.flag.skip = 0;
            if (T.isFake && T.isFake('auto')) T.removeFake('auto');
            /* 快进途中排下的 fun_delay(0ms) 回调会在松手之后再推一行 —— 清掉，
             * 然后自己把「可以点击」的状态补回来 */
            cancelBlockTimers();
            if (waitingAt < 0) global.fun_setting('cmd_open');
            T.create('click_block', function () { }, 120);
        } catch (e) { }
        /* 还原配音 + 落点那句重配（快进时关掉的） */
        if (S.ffVoiceWasOn) {
            voiceCall('toggle', true);
            S.ffVoiceWasOn = false;
            voiceCall('seek', Math.max(0, curIndex() - 1));
        }
        var b = byId('ts_ff');
        if (b) b.classList.remove('on');
        trace({ ev: 'ff-stop', index: curIndex() });
        return true;
    }

    /* ---------------------------------------------------------------- 前后一句 */
    function currentSentenceLine() {
        return Math.max(0, curIndex() - 1);
    }
    function prevSentence() {
        var n = findSay(Math.max(0, currentSentenceLine() - 1), -1);
        if (n < 0) n = 0;
        return seekTo(n);
    }
    function nextSentence() {
        var n = findSay(currentSentenceLine() + 1, +1);
        if (n < 0) n = Math.min(lineCount() - 1, curIndex());
        return seekTo(n);
    }

    /* ---------------------------------------------------------------- 控制条 UI */
    function paintRate() {
        var box = byId('ts_rates');
        if (!box) return;
        var kids = box.querySelectorAll('[data-rate]');
        for (var i = 0; i < kids.length; i++) {
            var r = parseFloat(kids[i].getAttribute('data-rate'));
            kids[i].classList.toggle('on', r === S.rate);
        }
        var tag = byId('ts_rate_now');
        if (tag) tag.textContent = S.rate + 'x';
    }
    function paintPlay() {
        var b = byId('ts_play');
        if (!b) return;
        b.textContent = S.paused ? '▶' : '❚❚';
        b.title = S.paused ? '继续（空格）' : '暂停（空格）';
        b.classList.toggle('on', S.paused);
    }
    function cycleRate(dir) {
        var i = RATES.indexOf(S.rate);
        if (i < 0) i = 1;
        i = clamp(i + dir, 0, RATES.length - 1);
        setRate(RATES[i]);
    }

    function indexFromX(clientX) {
        var track = byId('ts_track');
        if (!track) return 0;
        var r = track.getBoundingClientRect();
        var t = (clientX - r.left) / Math.max(1, r.width);
        t = clamp(t, 0, 1);
        var max = lineCount();
        return Math.round(t * Math.max(0, max - 1));
    }

    function paintDragPreview(n) {
        var fill = byId('ts_fill'), thumb = byId('ts_thumb'), cnt = byId('ts_count');
        var max = lineCount();
        var f = max > 1 ? (n / Math.max(1, max - 1)) * 100 : 0;
        if (fill) fill.style.width = clamp(f, 0, 100).toFixed(2) + '%';
        if (thumb) thumb.style.left = clamp(f, 0, 100).toFixed(2) + '%';
        if (cnt) cnt.textContent = n + ' / ' + max;
        paintNote('预览 → 第 ' + n + ' 行 · ' + lineLabel(n));
    }

    function bindBar() {
        var bar = byId('ts_bar');
        if (!bar) { warn('宿主页没有 #ts_bar，控制条不工作'); return false; }

        bar.addEventListener('click', function (ev) {
            var t = ev.target;
            if (!t || !t.getAttribute) return;
            var rate = t.getAttribute('data-rate');
            if (rate) { setRate(parseFloat(rate)); ev.preventDefault(); return; }
            switch (t.id) {
                case 'ts_prev': prevSentence(); break;
                case 'ts_next': nextSentence(); break;
                case 'ts_play': togglePause(); break;
            }
        });
        /* 快进：按住才跳，松手就停 */
        var ff = byId('ts_ff');
        if (ff) {
            var down = function (ev) { ev.preventDefault(); ev.stopPropagation(); try { ff.setPointerCapture(ev.pointerId); } catch (e) { } ffStart(); };
            var up = function (ev) { ev.preventDefault(); ev.stopPropagation(); stopFF(); };
            ff.addEventListener('pointerdown', down);
            ff.addEventListener('pointerup', up);
            ff.addEventListener('pointercancel', up);
            ff.addEventListener('pointerleave', function () { if (S.ff) stopFF(); });
            ff.addEventListener('click', function (ev) { ev.preventDefault(); ev.stopPropagation(); });
        }

        /* 进度条：按下预览、拖动预览、松手才真跳 */
        var track = byId('ts_track');
        if (track) {
            track.addEventListener('pointerdown', function (ev) {
                if (!lineCount()) return;
                ev.preventDefault();
                S.dragging = true;
                S.dragTarget = indexFromX(ev.clientX);
                try { track.setPointerCapture(ev.pointerId); } catch (e) { }
                var cls = byId('ts_track');
                if (cls) cls.classList.add('drag');
                paintDragPreview(S.dragTarget);
            });
            track.addEventListener('pointermove', function (ev) {
                if (!S.dragging) return;
                S.dragTarget = indexFromX(ev.clientX);
                paintDragPreview(S.dragTarget);
            });
            var endDrag = function (ev) {
                if (!S.dragging) return;
                S.dragging = false;
                var tr = byId('ts_track');
                if (tr) tr.classList.remove('drag');
                var n = S.dragTarget;
                S.dragTarget = -1;
                paintProgress(true);
                if (n >= 0) seekTo(n);
            };
            track.addEventListener('pointerup', endDrag);
            track.addEventListener('pointercancel', function () {
                S.dragging = false;
                var tr = byId('ts_track');
                if (tr) tr.classList.remove('drag');
                paintProgress(true);
            });
        }
        return true;
    }

    /* 舞台点击：暂停时点画面 = 继续（不要顺手推一句）；重放中忽略点击。
     * 引擎的推进监听在 #sys_clicker 上（click / mousedown / mouseup 三套），
     * 所以这几个事件都要在捕获阶段按住 —— pointerdown 拦不住 mousedown。 */
    function bindStageGuard() {
        var clicker = byId('sys_clicker');
        if (!clicker) return;
        clicker.addEventListener('pointerdown', function (ev) {
            if (S.paused) {
                ev.preventDefault(); ev.stopPropagation();
                resume();
                S.swallowClick = true;       /* 这一次点击只用来「继续」，别推剧情 */
                return;
            }
            if (isReplay()) { ev.preventDefault(); ev.stopPropagation(); }
        }, true);
        ['mousedown', 'mouseup', 'click', 'touchstart', 'touchend'].forEach(function (type) {
            clicker.addEventListener(type, function (ev) {
                if (S.paused || isReplay() || S.swallowClick) {
                    ev.preventDefault();
                    ev.stopPropagation();
                    if (type === 'click') S.swallowClick = false;
                }
            }, true);
        });
    }

    function bindKeys() {
        global.document.addEventListener('keydown', function (ev) {
            if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
            var k = ev.key;
            if (k === 'ArrowLeft') { ev.preventDefault(); ev.stopPropagation(); prevSentence(); }
            else if (k === 'ArrowRight') { ev.preventDefault(); ev.stopPropagation(); nextSentence(); }
            else if (k === ' ' || k === 'Spacebar' || ev.code === 'Space') {
                ev.preventDefault(); ev.stopPropagation(); togglePause();
            }
            else if (k === '[') { ev.preventDefault(); ev.stopPropagation(); cycleRate(-1); }
            else if (k === ']') { ev.preventDefault(); ev.stopPropagation(); cycleRate(+1); }
            else if (k === 'Escape') { stopFF(); }
        }, true);
    }

    /* ---------------------------------------------------------------- 轮询 */
    function tick() {
        if (!S.installed) return;
        paintProgress(false);
        if (S.ff) {
            /* 快进到片尾：引擎会 index=max → 下一次 txt_next 会重置整段剧情，这里截住 */
            if (curIndex() >= lineCount() && lineCount() > 0) stopFF();
        }
    }

    /* ---------------------------------------------------------------- 启动 */
    function install() {
        if (S.installed) return true;
        SYS = global.system; T = global.timer; D = global.data;
        if (!SYS || !T || !D) return false;
        installTimerHooks();
        installDelayHook();
        installDialogHook();
        installFadeHook();
        installNextHook();
        bindBar();
        bindStageGuard();
        bindKeys();
        paintRate();
        paintPlay();
        paintProgress(true);
        S.installed = true;
        voiceCall('setRate', S.rate);
        setInterval(tick, POLL_MS);
        log('控制条就绪：倍速', S.rate + 'x', '· 行数', lineCount(),
            '· 配音模块', voiceApi() ? '有' : '无');
        return true;
    }

    function waitEngine(tries) {
        tries = tries || 0;
        if (install()) return;
        if (tries > 600) { warn('等不到引擎（system/timer/data）'); return; }
        later(function () { waitEngine(tries + 1); }, 100);
    }

    /* ---------------------------------------------------------------- 对外 API（验收/调试用） */
    global.__SIM_UI__ = {
        ready: function () { return S.installed; },
        state: function () {
            return {
                installed: S.installed,
                rate: S.rate, paused: S.paused, ff: S.ff, dragging: S.dragging,
                replay: S.replay ? {
                    on: S.replay.on, target: S.replay.target, from: S.replay.from,
                    backward: S.replay.backward, landed: S.replay.landed,
                    landedLine: S.replay.landedLine, ms: Math.round(now() - S.replay.t0)
                } : null,
                index: curIndex(), max: lineCount(),
                hold: S.hold ? { kind: S.hold.kind, base: Math.round(S.hold.base) } : null,
                lastScheduled: S.lastScheduled,
                stats: S.stats,
                voice: voiceApi() ? Object.keys(voiceApi()) : []
            };
        },
        setRate: setRate,
        rate: function () { return S.rate; },
        seek: seekTo,
        prev: prevSentence,
        next: nextSentence,
        pause: pause,
        resume: resume,
        togglePause: togglePause,
        ffStart: ffStart,
        stopFF: stopFF,
        lineLabel: lineLabel,
        kind: kindOf,
        findSay: findSay,
        trace: function () { return S.trace.slice(); },
        /* 直接摸引擎的临时入口（验收脚本用） */
        engine: function () { return { timer: T, system: SYS, data: D }; }
    };

    if (global.document.readyState === 'loading') {
        global.document.addEventListener('DOMContentLoaded', function () { waitEngine(0); });
    } else {
        waitEngine(0);
    }
    log('模块已加载');
})(window);
