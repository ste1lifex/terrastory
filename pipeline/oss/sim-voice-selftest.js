/* sim-voice-selftest.js —— 配音命中率的自动验收
 *
 * 只做一件事：用引擎自己的 txt_click() 一句一句往下推，等 sim-voice.js
 * 判完当前句（命中或放弃）再推下一句，最后把统计打到 console + HUD。
 *
 * 用法：URL 带 ?drive=30[&dwell=260]
 *   drive  走到多少句就停（按「真正算台词的 epoch」计）
 *   dwell  每句命中最少停留多少 ms（想让配音播完就把 dwell 调大）
 *
 * 结果：console 打 [voice] SELFTEST {...}，页面 HUD 末行也打一份，
 *       window.__SIM_SELFTEST__ 里留完整对象。
 */
(function (global) {
    'use strict';

    var q = new URLSearchParams(global.location.search || '');
    var NEED = parseInt(q.get('drive') || q.get('selftest') || '0', 10);
    if (!NEED) return;

    var DWELL = parseInt(q.get('dwell') || '260', 10);
    var HOLD = q.get('hold') === '1';     /* 等一次真实点击再开跑：有了用户手势
                                           * 浏览器才会允许 play()，配音才真出声 */
    var TICK = 120;
    var IDLE_CAP = 4000;      /* 一句最多等这么久，超过就硬推下一句 */

    var result = {
        drive: NEED, dwell: DWELL,
        startedAt: new Date().toISOString(),
        finished: false, reason: '',
        steps: 0
    };

    function log() {
        var a = Array.prototype.slice.call(arguments);
        a.unshift('[voice][selftest]');
        try { console.log.apply(console, a); } catch (e) { }
    }

    function voice() { return global.__SIM_VOICE__; }

    function ready() {
        var v = voice();
        return !!(v && v.state.ready);
    }

    /* 预载完成前 dialog_output 只有状态文案；轮询到「单击开始剧情回顾」再动手 */
    function waitReady(cb) {
        var t0 = Date.now();
        (function poll() {
            var v = voice();
            var txt = (document.getElementById('dialog_output') || {}).textContent || '';
            if (v && v.state.ready && /单击开始|单击将重新开始|资源加载完毕/.test(txt)) return cb();
            if (Date.now() - t0 > 180000) { result.reason = 'preload-timeout'; return cb(); }
            setTimeout(poll, 300);
        })();
    }

    function click() {
        try {
            if (typeof global.txt_click !== 'function') return 'missing';
            global.txt_click();
            return 'ok';
        } catch (e) {
            /* 引擎偶尔会在某个命令上抛异常（引擎自己的 bug，不去改它）：
             * 记下来继续推，别让整轮验收挂掉 */
            result.clickErrors = (result.clickErrors || 0) + 1;
            if (result.clickErrors <= 5) {
                log('txt_click threw:', (e && e.message) || String(e));
            }
            return 'throw';
        }
    }

    function run() {
        var lastSentences = 0, lastMove = Date.now(), curEpoch = null, epochStart = 0;

        function step() {
            var v = voice();
            if (!v) { setTimeout(step, TICK); return; }
            var st = v.state;
            if (!st.ready) { setTimeout(step, TICK); return; }

            if (st.stats.sentences >= NEED) return finish('done');

            var ep = st.epoch;
            var now = Date.now();

            if (ep && ep !== curEpoch) {           /* 新的一句出现了 */
                curEpoch = ep;
                epochStart = now;
            }

            var txt = (document.getElementById('dialog_output') || {}).textContent || '';
            if (/剧情模拟已结束/.test(txt)) return finish('story-end');

            /* 当前句还没判完 → 等它（配音模块会给出 resolved） */
            if (ep && !ep.resolved && now - epochStart < IDLE_CAP) {
                setTimeout(step, TICK);
                return;
            }
            /* 已经命中的话，至少让音频播 dwell 这么久 */
            if (ep && ep.resolved && st.cur && st.audio && !st.audio.paused &&
                now - epochStart < DWELL) {
                setTimeout(step, TICK);
                return;
            }
            if (st.stats.sentences !== lastSentences) {
                lastSentences = st.stats.sentences;
                lastMove = now;
            }
            /* 稳住一下再推，避免把刚出现的句子推没了 */
            if (now - lastMove < DWELL) { setTimeout(step, TICK); return; }

            result.steps++;
            var rc = click();
            if (rc === 'missing') { result.reason = 'txt_click-missing'; return finish('no-click'); }
            if ((result.clickErrors || 0) > 20) { result.reason = 'click-errors'; return finish('click-errors'); }
            lastMove = now;
            setTimeout(step, TICK);
        }
        step();
    }

    function finish(why) {
        if (result.finished) return;
        result.finished = true;
        result.reason = result.reason || why;
        var v = voice();
        var sum = v ? v.summary() : null;
        result.summary = sum;
        result.finishedAt = new Date().toISOString();

        try {
            global.__SIM_SELFTEST__ = result;
            var vv = voice();
            if (vv) vv.state.selftestTitle =
                'SELFTEST ' + (sum ? (sum.hits + '/' + sum.sentences + ' ' +
                    (sum.hitRate != null ? Math.round(sum.hitRate * 100) + '%' : '-')) : '?') +
                ' reason=' + result.reason;
            if (vv && vv.state.enabled === false) { /* noop */ }
            if (vv && vv.refresh) { try { vv.refresh(); } catch (e) { } }
        } catch (e) { }

        try { document.title = 'SELFTEST ' + (sum ? sum.hits + '/' + sum.sentences : '?'); } catch (e) { }

        if (sum) {
            console.log('[voice] SELFTEST ' + JSON.stringify({
                sceneId: sum.sceneId, indexItems: sum.indexItems,
                sentences: sum.sentences, hits: sum.hits, misses: sum.misses,
                hitRate: sum.hitRate, byMode: sum.byMode,
                errors: sum.errors, blockedAutoplay: sum.blockedAutoplay,
                reason: result.reason, steps: result.steps
            }));
            var rows = sum.rows || [];
            rows.forEach(function (r, k) {
                if (r.kind === 'hit') {
                    console.log('[voice] line ' + (k + 1) + ' HIT  i=' + r.i + ' idx=' + r.idx +
                        ' by=' + r.by + ' ' + r.speaker + '/' + r.voice + ' ' + r.file);
                } else {
                    console.log('[voice] line ' + (k + 1) + ' MISS (' + r.reason + ') ' + r.shown);
                }
            });
        }
        log('finished:', result.reason);
    }

    log('armed: drive=' + NEED + ' dwell=' + DWELL + ' hold=' + HOLD);
    waitReady(function () {
        if (!HOLD) { log('preload ready, starting drive'); return run(); }
        log('preload ready, 等一次真实点击（拿用户手势）后开跑');
        var fired = false;
        var go = function () {
            if (fired) return;
            fired = true;
            document.removeEventListener('pointerdown', go, true);
            log('got user gesture, starting drive');
            setTimeout(run, 300);
        };
        document.addEventListener('pointerdown', go, true);
    });
})(window);
