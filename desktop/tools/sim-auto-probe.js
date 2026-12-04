/* sim-auto-probe.js —— 自动模式「配音时长 vs 实际停留时长」测量探针
 *
 * 由主进程 `--autova` 模式用 executeJavaScript 注入演出宿主页；只测量，不改引擎/配音逻辑。
 * 装上以后它做四件事：
 *   1. 包一层 window.txt_next：记下引擎「推进到下一句」的时刻（引擎内部调的就是这个全局函数）
 *   2. 包一层 window.timer.create / clear：记下引擎给 "txt" 计时器排了多长（这是「等多久」的真凭据）
 *   3. 订阅 __SIM_VOICE__.onEpoch：命中时记下配音时长、开播时刻、音频元素的原生 duration
 *   4. 一张 JSON 表挂到 window.__SIM_AUTOPROBE__，主进程轮询取走
 *
 * 每行（一句台词）字段：
 *   i / idx        剧情里的行号 / 配音索引序号
 *   text           台词（前 30 字）
 *   dur            配音时长（index.json 里 soundfile 量出来的秒数）
 *   epochAt        这句在 DOM 里出现（sim-voice 建 epoch）的时刻
 *   playAt         配音开播时刻
 *   advAt          引擎推进到下一句的时刻
 *   startDelayMs   出现 → 开播（打字机 + 匹配延迟）
 *   dwellMs        实际停留 = advAt - playAt（从配音开播算）
 *   holdMs         整句停留 = advAt - epochAt（含打字机）
 *   jumpMs         advAt - (playAt + dur*1000)：负数 = 配音没播完就跳了
 *   txtAtPinMs     命中瞬间引擎已排好的 "txt" 等待（旧行为=字数估时 1500+50*字数）
 *   txtAtAdvMs     推进前最后一次 "txt" 等待（修好后=配音剩余时长）
 *   nativeDur      音频元素原生 duration 的字符串形式（Infinity 会原样记成 "Infinity"）
 *   effDur         引擎实际看到的 duration（配音模块可能兜底过）
 *   audioAtAdvMs   推进瞬间配音播到第几秒（paused/ended 一并记）
 */
(function () {
    'use strict';

    if (window.__SIM_AUTOPROBE__) return window.__SIM_AUTOPROBE__.summary();

    var q = new URLSearchParams(location.search || '');
    var MAX = parseInt(q.get('sentences') || q.get('max') || '20', 10) || 20;
    var STALL_MS = 90000;

    var P = {
        installedAt: Date.now(), startedAt: Date.now(),
        max: MAX, rows: [], advCalls: 0, reason: '', finished: false,
        txtCreate: [], dynCreate: 0, dynClear: 0, txtClear: 0,
        lastRowAt: Date.now(), stall: null, errors: []
    };
    window.__SIM_AUTOPROBE__ = P;

    function now() { return Date.now(); }
    function voice() { return window.__SIM_VOICE__; }
    function err(where, e) {
        if (P.errors.length < 20) P.errors.push(where + ': ' + ((e && e.message) || e));
    }

    /* 原生 duration（不受配音模块的兜底 getter 影响）；Infinity/NaN 原样返回 */
    function nativeDur(a) {
        if (!a) return null;
        try {
            var d = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'duration');
            if (d && d.get) return d.get.call(a);
        } catch (e) { }
        try { return a.duration; } catch (e) { return null; }
    }
    function effDur(a) {
        if (!a) return null;
        try { return a.duration; } catch (e) { return null; }
    }

    /* ---------------------------------------------------------------- 1. txt_next */
    var _next = window.txt_next;
    if (typeof _next === 'function' && !window.txt_next.__probe) {
        var wrap = function () {
            var t = now();
            P.advCalls++;
            var cur = P.rows[P.rows.length - 1];
            if (cur && cur._advAt == null && cur._playAt != null) {
                cur._advAt = t;
                cur.dwellMs = t - cur._playAt;
                cur.holdMs = t - cur._epochAt;
                cur.jumpMs = cur.dur != null ? Math.round(t - (cur._playAt + cur.dur * 1000)) : null;
                /* 按配音倍速折算：2x 下 dur*1000/rate 才是「该等多久」 */
                cur.jumpMsRate = cur.dur != null
                    ? Math.round(t - (cur._playAt + (cur.dur * 1000) / (cur.rate || 1))) : null;
                cur.wallDurMs = cur.dur != null ? Math.round((cur.dur * 1000) / (cur.rate || 1)) : null;
                cur.txtAtAdvMs = P.lastTxtCreate ? P.lastTxtCreate.ms : null;
                var a = cur._audio;
                cur.audioAtAdvMs = a ? Math.round((a.currentTime || 0) * 1000) : null;
                cur.audioPausedAtAdv = a ? !!a.paused : null;
                cur.audioEndedAtAdv = a ? !!a.ended : null;
                delete cur._audio;
                P.lastRowAt = t;
                if (P.rows.length >= MAX) P.finished = true;
                if (P.rows.length >= MAX && typeof window.fun_auto_stop === 'function') {
                    try { window.fun_auto_stop(); } catch (e) { }
                }
            }
            return _next.apply(this, arguments);
        };
        wrap.__probe = true;
        window.txt_next = wrap;
    } else {
        err('wrap txt_next', 'txt_next 不是函数');
    }

    /* ------------------------------------------------------- 2. timer.create/clear */
    (function () {
        var t = window.timer;
        if (!t || typeof t.create !== 'function') { err('wrap timer', '没有 window.timer'); return; }
        if (t.create.__probe) return;
        var _create = t.create, _clear = t.clear;
        var create = function (n, f, ms, p) {
            var r = _create.call(this, n, f, ms, p);
            if (n === 'txt') {
                P.lastTxtCreate = { at: now(), ms: +ms };
                P.txtCreate.push({ at: now(), ms: +ms, row: P.rows.length });
                if (P.txtCreate.length > 200) P.txtCreate.shift();
            } else if (n === 'dynamic') {
                P.dynCreate++;
            }
            return r;
        };
        create.__probe = true;
        t.create = create;
        t.clear = function (n, s) {
            if (n === 'txt') P.txtClear++;
            if (n === 'dynamic') P.dynClear++;
            return _clear.call(this, n, s);
        };
    })();

    /* ------------------------------------------- 2b. 谁把自动模式关掉了（排查用） */
    /* stats.auto 的每次赋值都记一笔（带调用栈）——「点一下自动按钮，开了又立刻关」
     * 这种怪事全靠它定位（实测是本页 window.onload 被触发了两次 → complete() 跑了
     * 两遍 → #button_auto 上挂了两个 click 监听）。 */
    (function () {
        var s = window.system && window.system.stats;
        if (!s || Object.getOwnPropertyDescriptor(s, 'auto')) return;
        var v = !!s.auto;
        Object.defineProperty(s, 'auto', {
            configurable: true,
            get: function () { return v; },
            set: function (x) {
                P.autoSetLog = P.autoSetLog || [];
                if (P.autoSetLog.length < 20) {
                    P.autoSetLog.push({
                        v: !!x, at: now(),
                        stack: String((new Error()).stack || '').split('\n').slice(1, 5).join(' | ')
                    });
                }
                v = !!x;
            }
        });
    })();

    /* 自动模式开不起来时的兜底：照抄引擎 #button_auto 的 click 处理里「开」的那一段
     * （system.stats.auto / fun_setting("pre") / auto 计时器 / 第一次 txt_next），
     * 只为让测量能继续跑；是否真的需要兜底会记在 summary.fallbackAuto 里。 */
    P.startAuto = function () {
        var s = window.system;
        if (!s) return 'no-system';
        if (s.stats.auto) return 'already';
        s.stats.auto = true;
        if (s.txt.index == 0) { try { window.fun_setting('pre'); } catch (e) { } }
        try {
            window.timer.clear('auto');
            s.flag.auto = 1;
            window.timer.create('auto', function () { try { window.timer_auto(); } catch (e) { } }, 400, true);
            if (s.stats.click && !window.timer.hasTimer('dynamic') && !window.timer.hasTimer('txt')) window.txt_next();
        } catch (e) { err('startAuto', e); }
        P.fallbackAuto = true;
        return 'ok';
    };

    /* ---------------------------------------- 2c. fun_auto_stop 调用栈（排查用） */
    (function () {
        var f = window.fun_auto_stop;
        if (typeof f !== 'function' || f.__probe) return;
        var w = function () {
            P.autoStops = (P.autoStops || 0) + 1;
            if (!P.autoStopStack) {
                try { P.autoStopStack = String((new Error()).stack || '').split('\n').slice(1, 5).join(' / '); } catch (e) { }
            }
            return f.apply(this, arguments);
        };
        w.__probe = true;
        window.fun_auto_stop = w;
    })();

    /* ------------------------------------------------------ 3. 配音命中 → 记一行 */
    (function () {
        var v = voice();
        if (!v || typeof v.onEpoch !== 'function') { err('hook', '__SIM_VOICE__.onEpoch 没有'); return; }
        v.onEpoch(function (st, ep) {
            if (!ep || !ep.resolved || !ep.sentence) return;
            if (P.rows.length >= MAX) return;
            var row = {
                k: P.rows.length,
                hit: !!(st.cur && st.audio),
                i: st.cur ? st.cur.i : null,
                idx: st.cur ? st.cur.idx : null,
                text: String((st.cur && st.cur.text) || ep.shown || '').slice(0, 30),
                speaker: (st.cur && st.cur.speaker) || '',
                dur: st.cur && +st.cur.dur > 0 ? +st.cur.dur : null,
                by: ep.by || null,
                _epochAt: ep.startedAt,
                epochAt: ep.startedAt,
                _playAt: st.audio ? now() : null,
                playAt: st.audio ? now() : null,
                _audio: st.audio || null,
                _advAt: null,
                txtAtPinMs: P.lastTxtCreate ? P.lastTxtCreate.ms : null,
                rate: st.audio ? (st.audio.playbackRate || 1) : 1,
                nativeDur: st.audio ? String(nativeDur(st.audio)) : null,
                effDur: st.audio ? String(effDur(st.audio)) : null
            };
            if (row._playAt != null) row.startDelayMs = row._playAt - row._epochAt;
            if (!row.hit) { row._advAt = now(); row.holdMs = now() - ep.startedAt; }
            P.rows.push(row);
            P.lastRowAt = now();
        });
    })();

    /* ------------------------------------------------------------- 4. 状态/收尾 */
    function probeNow() {
        var el = null, hasEl = false, d = null, ct = null;
        try { el = document.getElementById('dialog_audio'); hasEl = !!el; } catch (e) { }
        if (el) { d = String(nativeDur(el)); ct = Math.round((el.currentTime || 0) * 1000) / 1000; }
        var sys = window.system || {};
        var tm = window.timer;
        return {
            t: now(),
            hasDialogAudio: hasEl,
            dialogAudioId: el && el.id || null,
            dialogAudioDur: d,
            dialogAudioCur: ct,
            inDom: el ? !!el.parentNode : null,
            parentId: el && el.parentNode ? (el.parentNode.id || el.parentNode.nodeName) : null,
            auto: !!(sys.stats && sys.stats.auto),
            txtTimer: !!(tm && tm.hasTimer && tm.hasTimer('txt')),
            dynamicTimer: !!(tm && tm.hasTimer && tm.hasTimer('dynamic')),
            idx: sys.txt ? sys.txt.index : null,
            paused: el ? !!el.paused : null
        };
    }

    P.probeNow = probeNow;

    P.stop = function () {
        try { if (typeof window.fun_auto_stop === 'function') window.fun_auto_stop(); } catch (e) { }
        try { document.getElementById('button_auto').click(); } catch (e) { }  // 保险：再点一次
    };

    P.summary = function () {
        var v = voice();
        var vs = v ? v.summary() : null;
        var rows = P.rows.map(function (r) {
            var o = {};
            for (var k in r) {
                if (k.charAt(0) === '_') continue;
                o[k] = r[k];
            }
            return o;
        });
        return {
            installedAt: P.installedAt, startedAt: P.startedAt,
            max: P.max, finished: P.finished, reason: P.reason,
            advCalls: P.advCalls, rows: rows,
            txtCreate: P.txtCreate.slice(-40),
            counts: { dynCreate: P.dynCreate, dynClear: P.dynClear, txtClear: P.txtClear },
            autoStops: P.autoStops || 0, autoStopStack: P.autoStopStack || null,
            autoSetLog: P.autoSetLog || [], fallbackAuto: !!P.fallbackAuto,
            stall: P.stall, errors: P.errors,
            voice: vs
        };
    };

    /* 卡死采样：超过 STALL_MS 没有新行就记一份现场（进度、计时器、屏幕文本） */
    setInterval(function () {
        if (P.rows.length >= MAX) return;
        if (now() - P.lastRowAt < STALL_MS) return;
        if (P.stall) return;
        var out = (document.getElementById('dialog_output') || {}).textContent || '';
        P.stall = {
            at: now(), rows: P.rows.length,
            dialog: out.slice(0, 80),
            state: probeNow()
        };
    }, 2000);

    return P.summary();
})();
