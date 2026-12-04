/* sim-ui-test.js —— 播放控制条验收脚本（由 main.js 的 --simui 模式注入宿主页）
 *
 * 页面里提供一组 phase，主进程一个一个跑、逐张截图、最后把结果写成 JSON：
 *   ref     在「刚载入」的干净页面上直接 seek(20) / seek(150)，拿到重建结果的参照
 *   seek    干净页面 → seek(100) → seek(20) → seek(150)，验「回退画面重建」
 *   rate    同一句在 1x / 2x 下量配音实际播放时长（应接近 2:1）
 *   typing  同一句在 1x / 2x 下量打字机耗时（2x 应明显快）
 *   ff      快进：按住 800ms 看推进了多少行、松手是否立刻停
 *   keys    键盘快捷键：→ 下一句 / 空格 暂停继续 / ] [ 调速
 *   bar     控制条本身：几何、进度条点击跳转、整窗截图
 *
 * 约定：截图由主进程拍，页面这边只发「请求」：
 *     T._shotReq = { name, clip }  →  主进程拍完把 _shotReq 置 null
 * 这样任意多的中间态截图都不用在页面里搞 canvas。
 */
(function () {
    'use strict';
    if (window.__SIMUITEST__) return;

    var T = window.__SIMUITEST__ = {
        running: false, logs: [], results: {}, _shotReq: null, phase: ''
    };

    /* ---------------------------------------------------------------- 小工具 */
    function log() {
        var a = Array.prototype.slice.call(arguments);
        T.logs.push(Math.round(now()) + ' ' + a.join(' '));
        if (T.logs.length > 400) T.logs.shift();
        try { console.log.apply(console, ['[simuitest]'].concat(a)); } catch (e) { }
    }
    function now() { return (window.performance && performance.now) ? performance.now() : Date.now(); }
    function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
    function until(fn, timeout, step) {
        var t0 = now();
        return new Promise(function (resolve) {
            (function poll() {
                var v = null;
                try { v = fn(); } catch (e) { }
                if (v) return resolve(v);
                if (now() - t0 > (timeout || 5000)) return resolve(null);
                setTimeout(poll, step || 50);
            })();
        });
    }
    function ui() { return window.__SIM_UI__; }
    function eng() { return { system: window.system, timer: window.timer, data: window.data }; }
    function $(id) { return document.getElementById(id); }
    function clipStage() {
        var r = $('sim_stage').getBoundingClientRect();
        return { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) };
    }
    function shot(name, clip, stable) {
        return new Promise(function (resolve) {
            T._shotReq = { name: name, clip: clip || null, stable: stable !== false, at: Math.round(now()) };
            var iv = setInterval(function () {
                if (!T._shotReq) { clearInterval(iv); resolve(true); }
            }, 50);
        });
    }

    /* ---------------------------------------------------------------- 引擎就绪 */
    function ready() {
        return until(function () {
            return (window.__SIM_READY__ && ui() && ui().ready() && eng().system &&
                eng().system.txt && eng().data && eng().data.txt && eng().data.txt.length) ? true : null;
        }, 40000, 120).then(function (ok) {
            if (!ok) throw new Error('引擎/控制条没有就绪');
            /* 倍速会记在 localStorage 里：每次相位从 1x 起跑，别串到上一轮 */
            try { ui().setRate(1); } catch (e) { }
            return document.fonts && document.fonts.ready ? document.fonts.ready : true;
        });
    }

    /* ---------------------------------------------------------------- 画面指纹 */
    /* 独立参照：直接扫 data.txt 里目标行之前的命令，算出「这一刻应该有谁、什么背景」。
     * 它和重放实现完全无关，所以能抓出「重放没把立绘重建回来」这类问题
     * （之前 ref 和 test 都是重放出来的，两边错得一样，指纹一致也发现不了）。 */
    function expectScene(target) {
        var d = eng().data.txt, max = Math.min(target + 1, d.length);
        var slots = { char_left: null, char_middle: null, char_right: null };
        var bg = null;
        for (var i = 0; i < max; i++) {
            var s = String(d[i] || '').trim();
            var m = s.match(/^\[(\w+)\s*(?:\(([^)]*)\))?\s*\]/);
            if (!m) continue;
            var cmd = m[1].toLowerCase(), args = m[2] || '';
            if (cmd === 'charslot' || cmd === 'character') {
                if (!args) { slots = { char_left: null, char_middle: null, char_right: null }; continue; }
                var sm = args.match(/slot\s*=\s*"([^"]*)"/i);
                var nm = args.match(/name\s*=\s*"([^"]*)"/i);
                if (!sm) continue;
                var key = { l: 'char_left', m: 'char_middle', r: 'char_right' }[sm[1].toLowerCase()] || ('char_' + sm[1]);
                if (!(key in slots)) continue;
                slots[key] = (nm && nm[1]) ? nm[1].replace(/#.*$/, '') : null;
            } else if (cmd === 'background') {
                var im = args.match(/image\s*=\s*"([^"]*)"/i);
                bg = (im && im[1]) ? im[1] : null;
            }
        }
        return { line: target, slots: slots, bg: bg };
    }
    function fileOf(u) {
        if (!u) return '';
        return String(u).replace(/^url\(["']?/, '').replace(/["']?\)$/, '')
            .replace(/^["']|["']$/g, '')
            .split('?')[0].split('/').pop();
    }
    function bgOf(el) {
        var s = el.getAttribute('style') || '';
        var m = s.match(/background-image:\s*url\(([^)]+)\)/);
        if (m) return fileOf(m[1]);
        return el.tagName + ':' + (el.className || '');
    }
    function sig() {
        var e = eng(), o = {
            back: [], char: {}, image: [], masker: [], item: [],
            idx: 0, max: 0, name: '', text: '', dialogShown: false
        };
        var b = $('sys_back');
        if (b) o.back = Array.prototype.map.call(b.children, bgOf);
        ['char_left', 'char_middle', 'char_right'].forEach(function (k) {
            var s = $(k);
            o.char[k] = s ? Array.prototype.map.call(s.querySelectorAll('canvas'), function (c) {
                return (c.getAttribute('data-n') || '?') + '@' + (c.style.left || '') + ',' + (c.style.top || '') +
                    ',' + (c.style.width || '');
            }) : null;
        });
        var im = $('sys_image');
        if (im) o.image = Array.prototype.map.call(im.children, bgOf);
        var mk = $('sys_masker');
        if (mk) o.masker = Array.prototype.map.call(mk.children, function (d) {
            return (d.id || '') + '/' + (d.className || '') + '/' + ((d.getAttribute('style') || '').slice(0, 60));
        });
        var it = $('sys_item');
        if (it) o.item = Array.prototype.map.call(it.children, function (d) {
            return d.tagName + '/' + (d.className || '');
        });
        o.idx = e.system.txt.index;
        o.max = e.system.txt.max || e.data.txt.length;
        o.name = ($('dialog_name') || {}).textContent || '';
        o.text = (($('dialog_output') || {}).textContent || '').slice(0, 100);
        var dlg = $('sys_dialog');
        o.dialogShown = !!(dlg && dlg.style.display !== 'none');
        return o;
    }

    /* ---------------------------------------------------------------- 跳转 + 等落地 */
    function seekWait(target, timeout) {
        var t0 = now();
        var before = ui().state().index;
        var started = ui().seek(target);
        var st0 = ui().state();
        return until(function () {
            var s = ui().state();
            if (s.replay) return null;
            if (now() - t0 < 160) return null;      /* 起步那一下别抢跑 */
            return s;
        }, timeout || 25000, 40).then(function (s) {
            if (!s) return { ok: false, before: before, target: target, started: started, ms: Math.round(now() - t0) };
            return wait(260).then(function () {          /* 让淡入/清理收干净 */
                var s2 = ui().state();
                return {
                    ok: true, before: before, target: target, started: started,
                    replay: st0.replay, ms: Math.round(now() - t0),
                    index: s2.index, max: s2.max,
                    stats: s2.stats
                };
            });
        });
    }

    /* ---------------------------------------------------------------- 相位：ref */
    function phaseRef() {
        var out = {};
        return ready().then(function () {
            return seekWait(20, 30000);
        }).then(function (r) {
            out.seek20 = r;
            out.sig20 = sig();
            out.exp20 = expectScene(20);
            return shot('ref20', clipStage());
        }).then(function () {
            return seekWait(150, 40000);
        }).then(function (r) {
            out.seek150 = r;
            out.sig150 = sig();
            out.exp150 = expectScene(150);
            return shot('ref150', clipStage());
        }).then(function () { return out; });
    }

    /* ---------------------------------------------------------------- 相位：seek */
    function phaseSeek() {
        var out = {};
        return ready().then(function () {
            return seekWait(100, 40000);
        }).then(function (r) {
            out.seek100 = r;
            out.sig100 = sig();
            out.exp100 = expectScene(100);
            return shot('a100', clipStage());
        }).then(function () {
            return seekWait(20, 40000);
        }).then(function (r) {
            out.seekBack20 = r;
            out.sigBack20 = sig();
            out.expBack20 = expectScene(20);
            return shot('back20', clipStage());
        }).then(function () {
            return seekWait(150, 40000);
        }).then(function (r) {
            out.seek150 = r;
            out.sigFwd150 = sig();
            out.expFwd150 = expectScene(150);
            return shot('fwd150', clipStage());
        }).then(function () { return out; });
    }

    /* ---------------------------------------------------------------- 相位：rate */
    function firstSayFrom(from) { return ui().findSay(from || 0, +1); }

    /* 等一句配音的 audio 元素出现（sim-voice 会先设 id 再 play） */
    function waitVoiceEl(timeout) {
        return until(function () {
            return document.getElementById('dialog_audio');
        }, timeout || 10000, 10);
    }

    /* 量「整句配音实际播了多久」：
     *   用元素自己的 playing / ended 事件计时（轮询会晚 200ms 才看到 currentTime>0，
     *   上一版就是这么把 2x 算成 2.2 倍的）。事件接不上就退回 currentTime 推算。 */
    function measureVoice(rate, line) {
        ui().setRate(rate);
        var out = { rate: rate, line: line };
        return seekWait(line, 30000).then(function (r) {
            out.seek = r;
            return waitVoiceEl(12000);
        }).then(function (a) {
            if (!a) { out.error = 'no-audio'; return out; }
            return new Promise(function (resolve) {
                var t0 = null, tEnd = null, src0 = null, ended = false;
                function finish(why) {
                    var wall = (t0 != null && tEnd != null) ? (tEnd - t0) : null;
                    out.why = why;
                    out.wallMs = wall == null ? null : Math.round(wall);
                    out.playbackRate = a.playbackRate;
                    out.durSrc = a.duration;
                    out.src0 = src0 == null ? null : +src0.toFixed(3);
                    out.srcDelta = (src0 != null) ? +(a.currentTime - src0).toFixed(3) : null;
                    out.speed = (wall && out.srcDelta) ? +(out.srcDelta / (wall / 1000)).toFixed(3) : null;
                    out.ended = !!a.ended;
                    out.preservesPitch = (typeof a.preservesPitch === 'boolean') ? a.preservesPitch : null;
                    var v = window.__SIM_VOICE__;
                    var lh = v && v.lastHit ? v.lastHit() : null;
                    out.voiceHit = lh ? { i: lh.i, by: lh.by, file: String(lh.file || '').slice(0, 44), dur: lh.dur } : null;
                    resolve(out);
                }
                a.addEventListener('playing', function () {
                    if (t0 == null) { t0 = now(); src0 = a.currentTime; }
                });
                a.addEventListener('ended', function () {
                    if (t0 == null) {                 /* 没接上 playing：按速率把起点倒推 */
                        var r0 = a.playbackRate || 1;
                        t0 = now() - ((a.duration || 0) * 1000) / r0;
                        src0 = 0;
                    }
                    ended = true; tEnd = now(); finish('event');
                });
                /* 兜底轮询：事件接不上（已经开播了/被浏览器吞了）就自己算 */
                var t1 = now();
                (function poll() {
                    if (ended) return;
                    if (t0 == null && a.currentTime > 0) {
                        /* 已经播了一会儿：按播放速率把起点倒推回去 */
                        var rateNow = a.playbackRate || 1;
                        t0 = now() - (a.currentTime * 1000) / rateNow;
                        src0 = 0;
                    }
                    if (a.ended && !ended) { ended = true; tEnd = a.currentTime >= (a.duration || 0) ? now() : now(); }
                    if (ended) return finish('poll');
                    if (now() - t1 > 60000) { tEnd = now(); return finish('timeout'); }
                    setTimeout(poll, 10);
                })();
            });
        });
    }

    function phaseRate() {
        var out = { samples: [] };
        return ready().then(function () {
            return until(function () {
                var v = window.__SIM_VOICE__;
                return (v && v.state && v.state.ready) ? v : null;
            }, 20000, 120);
        }).then(function () {
            var line = firstSayFrom(0);
            out.line = line;
            log('rate: 用第', line, '行那句配音');
            return measureVoice(1, line);
        }).then(function (a) {
            out.samples.push(a);
            return measureVoice(2, out.line);
        }).then(function (b) {
            out.samples.push(b);
            var s1 = out.samples[0] || {}, s2 = out.samples[1] || {};
            out.ratio = (s1.wallMs && s2.wallMs) ? +(s1.wallMs / s2.wallMs).toFixed(3) : null;
            return out;
        });
    }

    /* ---------------------------------------------------------------- 相位：typing */
    function normText(s) {
        return String(s || '').replace(/[\s\u3000]/g, '');
    }
    function findLongSay(minLen) {
        var d = eng().data.txt, max = Math.min(d.length, 200);
        for (var i = 0; i < max; i++) {
            if (ui().kind(i) !== 'say') continue;
            var raw = String(d[i] || '').replace(/^\[[^\]]*\]/, '');
            if (normText(raw).length >= (minLen || 26)) return i;
        }
        return -1;
    }

    function measureTyping(rate, line, anchor) {
        ui().setRate(rate);
        var out = { rate: rate, line: line, anchor: anchor };
        return seekWait(anchor, 30000).then(function (r) {
            out.seek = r;
            return wait(260);                       /* 等 finishReplay 排的 click_block 过期 */
        }).then(function () {
            if (typeof window.txt_click !== 'function') throw new Error('没有 txt_click');
            var before = normText(($('dialog_output') || {}).textContent);
            var t0 = now();
            window.txt_click();
            var target = normText(eng().system.txt.now);
            out.chars = target.length;
            out.sched = ui().state().lastScheduled;
            return until(function () {
                var cur = normText(($('dialog_output') || {}).textContent);
                return (target.length > 0 && cur.length >= target.length) ? cur : null;
            }, 20000, 8).then(function (cur) {
                out.ms = Math.round(now() - t0);
                out.got = cur ? cur.length : 0;
                out.text = (($('dialog_output') || {}).textContent || '').slice(0, 40);
                return out;
            });
        });
    }

    function phaseTyping() {
        var out = {};
        return ready().then(function () {
            var line = findLongSay(26);
            if (line < 0) throw new Error('找不到长台词');
            var anchor = ui().findSay(line - 1, -1);
            if (anchor < 0) anchor = line;
            out.line = line; out.anchor = anchor;
            out.lineLen = normText(String(eng().data.txt[line] || '').replace(/^\[[^\]]*\]/, '')).length;
            log('typing: 目标行', line, '锚点', anchor, '字数', out.lineLen);
            return measureTyping(1, line, anchor);
        }).then(function (a) {
            out.x1 = a;
            return measureTyping(2, out.line, out.anchor);
        }).then(function (b) {
            out.x2 = b;
            out.ratio = (out.x1 && out.x1.ms && b && b.ms) ? +(out.x1.ms / b.ms).toFixed(3) : null;
            return out;
        });
    }

    /* ---------------------------------------------------------------- 相位：ff */
    function phaseFF() {
        var out = {};
        return ready().then(function () {
            return seekWait(20, 30000);
        }).then(function (r) {
            out.start = r;
            out.idx0 = ui().state().index;
            var ok = ui().ffStart();
            out.started = ok;
            return wait(900).then(function () {
                out.idxDuring = ui().state().index;
                out.ffFlagDuring = eng().system.flag.skip;
                return shot('ff-during', clipStage(), false);   /* 快进中不会静止 */
            });
        }).then(function () {
            ui().stopFF();
            out.stoppedAt = ui().state().index;
            out.textAtStop = normText(($('dialog_output') || {}).textContent || '');
            out.timersAtStop = Object.keys(eng().timer.list || {});
            out.flagAtStop = eng().system.flag.skip;
            return wait(1200);
        }).then(function () {
            out.idxAfterStop = ui().state().index;
            out.textAfterStop = normText(($('dialog_output') || {}).textContent || '');
            out.flagAfterStop = eng().system.flag.skip;
            out.timersAfterStop = Object.keys(eng().timer.list || {});
            /* 松手后不该「换句」；打字机把当前这句打完会 +1 行（引擎 txt_stop 里 index++），
             * 但那还是同一句，用文本前缀判掉 */
            out.sameSentence = out.textAfterStop.indexOf(out.textAtStop.slice(0, 12)) === 0;
            out.advanceDuring = out.idxDuring - out.idx0;
            out.advanceAfterStop = out.idxAfterStop - out.stoppedAt;
            return out;
        });
    }

    /* ---------------------------------------------------------------- 相位：keys */
    function key(k, code) {
        var ev = new KeyboardEvent('keydown', {
            key: k, code: code || k, bubbles: true, cancelable: true
        });
        document.dispatchEvent(ev);
        return ev;
    }
    function phaseKeys() {
        var out = {};
        return ready().then(function () {
            return seekWait(20, 30000);
        }).then(function () {
            out.idx0 = ui().state().index;
            key('ArrowRight', 'ArrowRight');
            return until(function () {
                var s = ui().state();
                return (!s.replay && s.index > out.idx0) ? s : null;
            }, 20000, 50);
        }).then(function (s) {
            out.afterRight = { ok: !!s, index: s ? s.index : ui().state().index };
            /* ← 再回一句 */
            key('ArrowLeft', 'ArrowLeft');
            return until(function () {
                var st = ui().state();
                return (!st.replay && st.index < out.afterRight.index) ? st : null;
            }, 20000, 50);
        }).then(function (s) {
            out.afterLeft = { ok: !!s, index: s ? s.index : ui().state().index };
            /* 空格：暂停要在「正在打字」的时候试（空闲等点击时没有可暂停的东西） */
            return seekWait(20, 30000);
        }).then(function () { return wait(320); })
            .then(function () {
                window.txt_click();                  /* 起一句，打字机开始 */
                return wait(140);
            }).then(function () {
                out.typedAtPause = normText(($('dialog_output') || {}).textContent).length;
                out.sched = ui().state().lastScheduled;
                key(' ', 'Space');
                return wait(120);
            }).then(function () {
                out.pausedAfterSpace = ui().state().paused;
                out.hold = ui().state().hold;
                return wait(420);
            }).then(function () {
                out.typedWhilePaused = normText(($('dialog_output') || {}).textContent).length;
                key(' ', 'Space');
                return wait(420);
            }).then(function () {
                out.pausedAfterSpace2 = ui().state().paused;
                out.typedAfterResume = normText(($('dialog_output') || {}).textContent).length;
                key(']', 'BracketRight');
                out.rateAfterBracket = ui().rate();
                key('[', 'BracketLeft');
                out.rateAfterBracket2 = ui().rate();
                return out;
            });
    }

    /* ---------------------------------------------------------------- 相位：autoseek */
    /* 自动模式开着的时候跳转：跳完还得继续自动往下跑（等配音播完再推）。 */
    function phaseAutoSeek() {
        var out = { startedAt: Math.round(now()) };
        return ready().then(function () {
            return until(function () {
                var v = window.__SIM_VOICE__;
                return (v && v.state && v.state.ready) ? v : null;
            }, 20000, 120);
        }).then(function () {
            return seekWait(20, 30000);
        }).then(function () {
            /* 点引擎自己的「自动」按钮（它的 click 监听里有完整开自动逻辑） */
            var b = $('button_auto');
            if (b) b.click();
            return wait(600);
        }).then(function () {
            out.autoOn = !!(eng().system.stats && eng().system.stats.auto);
            out.idxBeforeSeek = ui().state().index;
            return seekWait(80, 40000);
        }).then(function (r) {
            out.seek = r;
            out.idxAfterSeek = ui().state().index;
            out.autoAfterSeek = !!(eng().system.stats && eng().system.stats.auto);
            /* 等这句配音挂上，记它的真实时长：自动模式应该等它播完再推 */
            return until(function () { return $('dialog_audio'); }, 8000, 20);
        }).then(function (a) {
            out.audioDur = a ? a.duration : null;
            out.audioRate = a ? a.playbackRate : null;
            var waitMs = Math.min(20000, Math.max(3000, (out.audioDur || 3) * 1000 / (out.audioRate || 1) + 2500));
            out.waitedMs = Math.round(waitMs);
            return wait(waitMs);
        }).then(function () {
            out.idxLater = ui().state().index;
            out.movedAfterSeek = out.idxLater - out.idxAfterSeek;
            out.audioAtCheck = (function () {
                var a = $('dialog_audio');
                return a ? { cur: +a.currentTime.toFixed(2), dur: a.duration, ended: !!a.ended } : null;
            })();
            out.autoLater = !!(eng().system.stats && eng().system.stats.auto);
            out.rate = ui().rate();
            out.timers = Object.keys(eng().timer.list || {});
            out.flag = { auto: eng().system.flag.auto, skip: eng().system.flag.skip, respond: eng().system.flag.respond };
            out.stats = { reset: eng().system.stats.reset, click: eng().system.stats.click, auto: eng().system.stats.auto };
            out.dialog = normText(($('dialog_output') || {}).textContent || '').slice(0, 40);
            out.trace = ui().trace();
            var v = window.__SIM_VOICE__;
            out.voiceSummary = v && v.summary ? (function () {
                var s = v.summary();
                return { sentences: s.sentences, hits: s.hits, misses: s.misses, seeks: s.seeks, rate: s.rate };
            })() : null;
            return out;
        });
    }

    /* ---------------------------------------------------------------- 相位：bar */
    function phaseBar() {
        var out = {};
        return ready().then(function () {
            /* 先跳到一个有画面的位置，整窗截图才看得出「控制条 + 进度」 */
            return seekWait(20, 30000);
        }).then(function () {
            out.stage = clipStage();
            out.vw = window.innerWidth;
            out.vh = window.innerHeight;
            out.bar = (function () {
                var b = $('ts_bar');
                var r = b.getBoundingClientRect();
                return {
                    x: Math.round(r.x), y: Math.round(r.y),
                    w: Math.round(r.width), h: Math.round(r.height),
                    viewportBottom: Math.round($('ts_viewport').getBoundingClientRect().bottom),
                    stageBottom: Math.round($('sim_stage').getBoundingClientRect().bottom),
                    overlap: Math.round($('sim_stage').getBoundingClientRect().bottom - r.y)
                };
            })();
            out.rates = Array.prototype.map.call(document.querySelectorAll('#ts_rates [data-rate]'), function (b) {
                return b.getAttribute('data-rate') + (b.classList.contains('on') ? '*' : '');
            });
            out.statusAfterSeek = ui().state();
            return shot('bar-full', null);
        }).then(function () {
            /* 合成一次「点进度条 30% 处」：pointerdown → pointerup */
            var track = $('ts_track');
            var r = track.getBoundingClientRect();
            var max = ui().state().max;
            var x = Math.round(r.left + r.width * 0.30);
            var y = Math.round(r.top + r.height / 2);
            var opt = { bubbles: true, cancelable: true, clientX: x, clientY: y, pointerId: 1, pointerType: 'mouse' };
            out.clickX = x;
            out.expectLine = Math.round(0.30 * Math.max(0, max - 1));
            out.before = ui().state().index;
            track.dispatchEvent(new PointerEvent('pointerdown', opt));
            out.previewNote = ($('ts_note') || {}).textContent;
            track.dispatchEvent(new PointerEvent('pointerup', opt));
            return until(function () {
                var s = ui().state();
                return !s.replay ? s : null;
            }, 30000, 50).then(function (s) {
                out.afterClick = s ? { index: s.index } : null;
                out.note = ($('ts_note') || {}).textContent;
                return wait(300);
            });
        }).then(function () {
            out.sigAfterClick = sig();
            return shot('bar-after-click', clipStage());
        }).then(function () { return out; });
    }

    /* ---------------------------------------------------------------- 入口 */
    var PHASES = {
        ref: phaseRef, seek: phaseSeek, rate: phaseRate,
        typing: phaseTyping, ff: phaseFF, keys: phaseKeys,
        autoseek: phaseAutoSeek, bar: phaseBar
    };

    T.run = function (name) {
        if (T.running) return Promise.resolve({ error: 'busy' });
        var fn = PHASES[name];
        if (!fn) return Promise.resolve({ error: 'unknown phase ' + name });
        T.running = true;
        T.phase = name;
        T.logs.length = 0;
        log('phase', name, 'start');
        return fn().then(function (r) {
            T.results[name] = r;
            T.running = false;
            log('phase', name, 'done');
            return { phase: name, result: r, logs: T.logs.slice() };
        }).catch(function (e) {
            T.running = false;
            log('phase', name, 'FAILED:', (e && e.message) || String(e));
            return { phase: name, error: (e && e.stack) || String(e), logs: T.logs.slice() };
        });
    };
    T.info = function () {
        return {
            ui: ui() ? ui().state() : null,
            phase: T.phase, running: T.running,
            url: location.href
        };
    };
    log('test script installed');
    return 'installed';
})();
