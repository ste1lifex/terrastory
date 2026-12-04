'use strict';
/**
 * 准备页（web/setup.html）—— 首次准备 + 之后随时回来「检查更新 / 修复素材」。
 *
 * 后端接口（app.py）：
 *   GET  /api/setup/status             各块就绪 / 体积 / 磁盘
 *   POST /api/setup/start              {what: assets|model|indexes|all, force}
 *   GET  /api/setup/job/{id}           进度（800ms 轮询）
 *   POST /api/setup/job/{id}/cancel    取消（后端杀进程树）
 *
 * 入口：
 *   - Electron 启动时 /api/setup/status 的 ready=false → 窗口直接加载本页
 *   - 正常界面导航栏的「准备」（main.js 注入）→ 随时回来
 *   - 素材更新 / 被误删 → 「检查更新 / 修复素材」强制重扫（bootstrap --force，
 *     已下好的文件不会重下，只补新增 / 缺失 / 损坏的）
 *
 * 配音模型不是可选项：没有它「生成」页无法配音，状态里的 ready 也要求它。
 * 页面会写清这个后果，但不把「跳过」当成一等公民 —— 只有素材 + 索引先齐、
 * 模型还没下完时，才留一个低优先级的「先进入（配音暂不可用）」。
 */
(function () {
  const UI_ORDER = ['assets', 'model', 'indexes'];
  const NUM = { assets: '①', model: '②', indexes: '③' };
  const TITLES = {
    assets: '剧情与美术素材',
    model: '配音模型',
    indexes: '索引',
  };
  const SUBTITLE = {
    assets: '剧情目录 / 章节正文 / 立绘 / 背景 / 音效 / 参考音色',
    model: 'GLM-TTS 权重 + 推理代码；没有它「生成」页无法配音',
    indexes: '搜索索引 / 拼音索引 / 立绘缩略图',
  };
  const ACT_LABEL = {
    assets: '开始下载',
    model: '开始下载',
    indexes: '建立索引',
  };
  const READY_ACT = {
    assets: '检查更新 / 修复',
    model: '校验 / 补全',
    indexes: '重建索引',
  };
  const EST_FALLBACK = {
    assets: '约 11 GB',
    model: '约 8.3 GB',
    indexes: '约 30 MB',
  };

  const $ = (sel) => document.querySelector(sel);
  const state = {
    status: null,
    job: null,
    jobTimer: 0,
    statusTimer: 0,
    readonlyArmed: 0,
    locked: false,
  };

  // ------------------------------------------------------------ 后端地址
  function apiBase() {
    // Electron 换页时后端可能比窗口晚就绪，主进程会把地址写进 ?api=
    // （preload 的 --ts-api-base 是窗口创建时固定的，换页后可能还是空串）
    try {
      const q = new URLSearchParams(location.search).get('api') || '';
      if (/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\]):\d+$/.test(q)) {
        return q.replace(/\/+$/, '');
      }
    } catch (e) { /* 没有 URLSearchParams 的环境 */ }
    try {
      if (window.terrastory && typeof window.terrastory.apiBase === 'function') {
        return String(window.terrastory.apiBase() || '').replace(/\/+$/, '');
      }
    } catch (e) { /* 浏览器模式没有 preload */ }
    return String(window.tsApiBase || '').replace(/\/+$/, '');
  }

  async function api(path, opts) {
    const res = await fetch(apiBase() + path, Object.assign({
      headers: { 'Content-Type': 'application/json' },
    }, opts || {}));
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = { error: text }; }
    if (!res.ok) {
      const err = new Error((data && (data.detail || data.error)) || ('HTTP ' + res.status));
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // ------------------------------------------------------------ 格式化
  function fmtBytes(n) {
    n = Number(n) || 0;
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return (i === 0 ? Math.round(n) : n.toFixed(n >= 100 ? 0 : 1)) + ' ' + units[i];
  }
  function fmtSpeed(n) {
    return (Number(n) || 0) > 0 ? fmtBytes(n) + '/s' : '';
  }
  function fmtEta(done, total, speed) {
    if (!speed || !total || done >= total) return '';
    const sec = Math.max(1, Math.round((total - done) / speed));
    if (sec < 90) return '约 ' + sec + ' 秒';
    if (sec < 3600) return '约 ' + Math.round(sec / 60) + ' 分钟';
    return '约 ' + (sec / 3600).toFixed(1) + ' 小时';
  }
  function pctOf(item) {
    if (!item) return 0;
    if (item.percent != null) return Math.max(0, Math.min(100, Number(item.percent) || 0));
    if (item.estBytes) return Math.max(0, Math.min(100, (item.bytes || 0) * 100 / item.estBytes));
    return 0;
  }
  function estOf(item) {
    if (!item) return 0;
    return Number(item.estBytes || item.total || 0) || 0;
  }

  // ------------------------------------------------------------ 卡片
  function buildCards() {
    const list = $('#setupList');
    list.textContent = '';
    UI_ORDER.forEach((key) => {
      const card = document.createElement('article');
      card.className = 'setup-card';
      card.dataset.key = key;
      card.innerHTML = [
        '<div class="setup-card-head">',
        '  <span class="setup-no">' + NUM[key] + '</span>',
        '  <div class="setup-card-title">',
        '    <h2 data-role="title"></h2>',
        '    <p data-role="sub"></p>',
        '  </div>',
        '  <div class="setup-card-side">',
        '    <span class="setup-est" data-role="est"></span>',
        '    <span class="setup-tag" data-role="tag">检查中</span>',
        '  </div>',
        '  <button type="button" class="setup-btn setup-btn-sm" data-role="act">开始</button>',
        '</div>',
        '<div class="setup-bar"><i data-role="bar"></i></div>',
        '<div class="setup-card-meta">',
        '  <span data-role="pct">—</span>',
        '  <span data-role="bytes"></span>',
        '  <span data-role="speed"></span>',
        '  <span data-role="eta"></span>',
        '</div>',
        '<div class="setup-card-phase" data-role="phase"></div>',
        '<div class="setup-card-hint" data-role="hint" hidden></div>',
      ].join('\n');
      list.appendChild(card);
      // 状态还没回来之前先占好位（不闪空卡）
      card.querySelector('[data-role="title"]').textContent = TITLES[key];
      card.querySelector('[data-role="sub"]').textContent = SUBTITLE[key];
      card.querySelector('[data-role="est"]').textContent = EST_FALLBACK[key];
      card.querySelector('[data-role="tag"]').textContent = '检查中';
      card.querySelector('[data-role="bar"]').classList.add('is-indeterminate');
      const btn = card.querySelector('[data-role="act"]');
      btn.textContent = ACT_LABEL[key];
      btn.disabled = true;
      btn.addEventListener('click', () => onCardAction(key));
    });
  }

  function cardOf(key) {
    return document.querySelector('.setup-card[data-key="' + key + '"]');
  }

  function itemByKey(data, key) {
    if (!data || !data.items) return null;
    for (let i = 0; i < data.items.length; i += 1) {
      if (data.items[i].key === key) return data.items[i];
    }
    return null;
  }

  function jobItem(key) {
    if (!state.job || !state.job.items) return null;
    return state.job.items[key] || null;
  }

  /** 刷新一张卡：正在跑的任务 > /status 的盘上状态。 */
  function paintCard(key) {
    const card = cardOf(key);
    if (!card) return;
    const base = itemByKey(state.status, key) || {};
    const ji = jobItem(key);
    const running = state.job && (state.job.status === 'queued' || state.job.status === 'running');
    const ready = !!base.ready;
    let itemStatus = ji ? ji.status : (ready ? 'done' : 'pending');
    // 任务还没轮到的块（pending / skipped）如果盘上其实已就绪，照实显示「已就绪」
    if (ji && (itemStatus === 'pending' || itemStatus === 'skipped') && ready) {
      itemStatus = 'done';
    }
    const completed = itemStatus === 'done' || (ready && !ji);
    const percent = completed ? 100 : (ji ? pctOf(ji) : pctOf(base));
    const done = ji && ji.done ? ji.done : (base.bytes || 0);
    const total = ji && ji.total ? ji.total : estOf(base);
    const speed = ji ? (Number(ji.speed) || 0) : 0;
    const phase = ji && ji.phase ? ji.phase : '';

    card.dataset.state = itemStatus;
    card.querySelector('[data-role="title"]').textContent = base.title || TITLES[key];
    card.querySelector('[data-role="sub"]').textContent = SUBTITLE[key];
    const est = estOf(base);
    card.querySelector('[data-role="est"]').textContent = est
      ? '约 ' + fmtBytes(est) : EST_FALLBACK[key];

    const tag = card.querySelector('[data-role="tag"]');
    tag.className = 'setup-tag';
    if (itemStatus === 'running') { tag.textContent = '进行中'; tag.classList.add('is-run'); }
    else if (itemStatus === 'failed') { tag.textContent = '失败'; tag.classList.add('is-bad'); }
    else if (itemStatus === 'cancelled') { tag.textContent = '已取消'; tag.classList.add('is-warn'); }
    else if (itemStatus === 'done') { tag.textContent = '已就绪'; tag.classList.add('is-ok'); }
    else if (itemStatus === 'skipped') { tag.textContent = '未执行'; tag.classList.add('is-warn'); }
    else { tag.textContent = '未就绪'; }

    const bar = card.querySelector('[data-role="bar"]');
    bar.style.width = Math.max(0, Math.min(100, percent)).toFixed(1) + '%';
    bar.classList.toggle('is-indeterminate', itemStatus === 'running' && !total);

    card.querySelector('[data-role="pct"]').textContent = completed
      ? '已就绪'
      : (total ? percent.toFixed(percent >= 10 ? 0 : 1) + '%' : '—');
    card.querySelector('[data-role="bytes"]').textContent = completed
      ? fmtBytes(done)
      : (total ? fmtBytes(done) + ' / ' + fmtBytes(total) : (done ? fmtBytes(done) : ''));
    card.querySelector('[data-role="speed"]').textContent = running ? fmtSpeed(speed) : '';
    card.querySelector('[data-role="eta"]').textContent =
      running ? fmtEta(done, total, speed) : '';

    const phaseEl = card.querySelector('[data-role="phase"]');
    if (itemStatus === 'running') {
      phaseEl.textContent = '当前：' + (phase || '准备中…');
    } else if (itemStatus === 'failed') {
      phaseEl.textContent = '已停止（已下载的文件会保留）';
    } else if (itemStatus === 'cancelled') {
      phaseEl.textContent = '已取消（已下载的文件会保留）';
    } else if (completed) {
      phaseEl.textContent = key === 'indexes'
        ? '索引已建立（素材更新后可在这里重建）'
        : (key === 'assets' ? '文件已就绪（剧情更新后点「检查更新 / 修复」）'
          : '文件已就绪（可点「校验 / 补全」修复或补增量）');
    } else {
      phaseEl.textContent = '';
    }

    const hint = card.querySelector('[data-role="hint"]');
    const hintText = ji && ji.status === 'failed' && state.job && state.job.hint
      ? state.job.hint : '';
    hint.hidden = !hintText;
    hint.textContent = hintText;

    const act = card.querySelector('[data-role="act"]');
    act.disabled = !!running;
    if (itemStatus === 'running') {
      act.textContent = '进行中…';
    } else if (itemStatus === 'failed') {
      act.textContent = '重试';
      act.disabled = false;
    } else if (itemStatus === 'cancelled') {
      act.textContent = (Number((ji && ji.done) || 0) > 0) ? '继续下载' : ACT_LABEL[key];
      act.disabled = false;
    } else if (key === 'indexes' && !assetsReady()) {
      act.textContent = '先下完素材';
      act.disabled = true;
    } else if (completed) {
      act.textContent = READY_ACT[key] || '重新检查';
    } else {
      act.textContent = ACT_LABEL[key] || '开始';
    }
    act.title = key === 'indexes' && !assetsReady() ? '素材下载完成后才能建立索引' : '';
  }

  function assetsReady() {
    const a = itemByKey(state.status, 'assets');
    return !!(a && a.ready);
  }

  function modelReady() {
    const m = itemByKey(state.status, 'model');
    return !!(m && m.ready);
  }

  /** 素材 + 索引（阅读 / 演出的最低要求）。 */
  function coreReady() {
    const a = itemByKey(state.status, 'assets');
    const i = itemByKey(state.status, 'indexes');
    return !!(a && a.ready && i && i.ready);
  }

  /** 三块都齐：/api/setup/status 的 ready 也是这个口径（配音模型不是可选项）。 */
  function allReady() {
    return coreReady() && modelReady();
  }

  function paintAll() {
    UI_ORDER.forEach(paintCard);
    paintChrome();
  }

  // ------------------------------------------------------------ 页脚 / 顶部
  function paintChrome() {
    const running = state.job && (state.job.status === 'queued' || state.job.status === 'running');
    const core = coreReady();
    const all = allReady();
    const status = state.status;
    const btnAll = $('#btnAll');
    const btnCancel = $('#btnCancel');
    const btnCheck = $('#btnCheck');
    const btnEnter = $('#btnEnter');
    const btnReadonly = $('#btnReadonly');

    btnAll.hidden = !!running || all;
    btnCancel.hidden = !running;
    btnCheck.hidden = !!running || !assetsReady() || all;
    btnEnter.hidden = !all;
    btnReadonly.hidden = !(core && !all) || !!running;

    if (running) {
      btnCancel.disabled = state.job.status === 'queued';
      btnCancel.textContent = state.job && state.job.phase === '正在取消…' ? '正在取消…' : '取消';
    }
    if (!running && state.job && state.job.status === 'failed') {
      btnAll.textContent = '重试';
    } else if (!running && core && !all) {
      btnAll.textContent = '下载配音模型';
    } else if (!running && !core && assetsPartial()) {
      btnAll.textContent = '继续准备';
    } else {
      btnAll.textContent = '全部开始';
    }
    btnReadonly.textContent = state.readonlyArmed
      ? '仍要进入？配音暂不可用' : '先进入（配音暂不可用）';
    btnReadonly.classList.toggle('is-warn', !!state.readonlyArmed);

    const sub = $('#setupSub');
    if (running) {
      const j = state.job;
      sub.textContent = (j.what === 'all' ? '正在准备：' : '正在处理：')
        + (j.phase || '准备中') + (j.percent ? ' · ' + Math.round(j.percent) + '%' : '');
    } else if (all) {
      sub.textContent = '准备完成，可以进入应用。';
    } else if (core) {
      sub.textContent = '素材与索引已就绪；配音模型还没下载 —— 阅读 / 演出可用，但「生成」页无法配音。';
    } else if (status) {
      sub.textContent = '还缺一些文件。点「全部开始」一次备齐；之后剧情更新或素材损坏，也能回到这里修复。';
    } else {
      sub.textContent = '正在检查本地文件…';
    }

    const disk = $('#setupDisk');
    if (status && status.disk && status.disk.free >= 0) {
      const free = Number(status.disk.free) || 0;
      const need = estimateNeed();
      disk.textContent = '磁盘剩余 ' + fmtBytes(free)
        + (need > 0 && free < need ? ' · 还差约 ' + fmtBytes(need - free) : '');
      disk.classList.toggle('is-warn', need > 0 && free < need);
    } else {
      disk.textContent = '';
    }

    const note = $('#setupNote');
    if (state.job && state.job.status === 'failed') {
      note.textContent = '任务失败：点「重试」会从断点继续，已下载的不会丢；原因见上面对应卡片和日志。';
      note.classList.add('is-warn');
    } else if (state.readonlyArmed) {
      note.textContent = '再点一次就带着现有文件进入：阅读 / 演出可用，「生成」页的配音不可用，之后可回「准备」补下载。';
      note.classList.add('is-warn');
    } else if (core && !all) {
      note.textContent = '配音模型未下载：可以先进去阅读 / 演出，但「生成」页无法配音；建议下完再进入。';
      note.classList.add('is-warn');
    } else {
      note.textContent = '素材、索引、配音模型都就绪后点「进入」；之后在应用里也能从导航的「准备」回到这里检查更新。';
      note.classList.remove('is-warn');
    }
  }

  function assetsPartial() {
    const a = itemByKey(state.status, 'assets');
    return !!(a && !a.ready && Number(a.bytes) > 0);
  }

  function estimateNeed() {
    if (!state.status) return 0;
    let need = 0;
    (state.status.items || []).forEach((it) => {
      if (it.ready) return;
      need += Math.max(0, (Number(it.estBytes) || 0) - (Number(it.bytes) || 0));
    });
    return need;
  }

  // ------------------------------------------------------------ 日志
  function setLog(lines) {
    const body = $('#logBody');
    const nearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
    body.textContent = (lines || []).join('\n');
    if (!body.hidden && nearBottom) body.scrollTop = body.scrollHeight;
    $('#logMeta').textContent = lines && lines.length
      ? lines.length + ' 行 · ' + (state.job ? state.job.status : '')
      : '等待开始';
  }

  function toggleLog() {
    const body = $('#logBody');
    const btn = $('#logToggle');
    const next = body.hidden;
    body.hidden = !next;
    btn.setAttribute('aria-expanded', String(next));
    btn.querySelector('.setup-log-caret').textContent = next ? '▾' : '▸';
    if (next) body.scrollTop = body.scrollHeight;
  }

  // ------------------------------------------------------------ 数据刷新
  async function refreshStatus() {
    try {
      const data = await api('/api/setup/status');
      state.status = data;
      paintAll();
      const running = data.running || null;
      if (running && (!state.job || state.job.id !== running.id)) {
        state.job = Object.assign({ items: {} }, running);
        startJobPolling();
      }
      return data;
    } catch (e) {
      $('#setupSub').textContent = '后端还没就绪，正在重试…（' + e.message + '）';
      $('#setupDisk').textContent = '';
      clearTimeout(state.statusTimer);
      state.statusTimer = setTimeout(refreshStatus, 2000);
      return null;
    }
  }

  function startJobPolling() {
    stopJobPolling();
    if (!state.job || !state.job.id) return;
    const tick = async () => {
      try {
        const job = await api('/api/setup/job/' + encodeURIComponent(state.job.id));
        state.job = job;
        paintAll();
        setLog(job.logTail);
        if (job.status === 'queued' || job.status === 'running') {
          state.jobTimer = setTimeout(tick, 800);
          return;
        }
        stopJobPolling();
        await refreshStatus();
        paintAll();
      } catch (e) {
        // 后端重启 / 任务被清掉：别卡死在轮询里
        stopJobPolling();
        state.job = null;
        paintAll();
        state.statusTimer = setTimeout(refreshStatus, 1500);
      }
    };
    tick();
  }

  function stopJobPolling() {
    if (state.jobTimer) {
      clearTimeout(state.jobTimer);
      state.jobTimer = 0;
    }
  }

  // ------------------------------------------------------------ 操作
  async function startWhat(what, force) {
    if (state.locked) return;
    state.locked = true;
    clearTimeout(state.readonlyReset);
    state.readonlyArmed = 0;
    try {
      const r = await api('/api/setup/start', {
        method: 'POST',
        body: JSON.stringify({ what: what, force: !!force }),
      });
      state.job = {
        id: r.jobId, what: r.what || what, force: !!force, status: 'queued', phase: '排队中',
        percent: 0, items: {}, logTail: [],
      };
      paintAll();
      startJobPolling();
    } catch (e) {
      $('#setupNote').textContent = '启动失败：' + e.message;
      $('#setupNote').classList.add('is-warn');
    } finally {
      state.locked = false;
    }
  }

  async function cancelJob() {
    if (!state.job || !state.job.id) return;
    $('#btnCancel').disabled = true;
    $('#btnCancel').textContent = '正在取消…';
    try {
      await api('/api/setup/job/' + encodeURIComponent(state.job.id) + '/cancel', {
        method: 'POST', body: '{}',
      });
      startJobPolling();     // 立刻再拉一次，让「正在取消 → 已取消」更快出现
    } catch (e) {
      $('#setupNote').textContent = '取消失败：' + e.message;
    }
  }

  function onCardAction(key) {
    if (state.job && (state.job.status === 'queued' || state.job.status === 'running')) return;
    if (key === 'indexes' && !assetsReady()) return;
    const base = itemByKey(state.status, key);
    if (base && base.ready && key === 'assets') {
      // 检查更新 / 修复：素材重扫 + 索引重建（bootstrap --force，幂等，旧文件不重下）
      startWhat('all', true);
      return;
    }
    startWhat(key, false);
  }

  function enterApp() {
    location.replace('index.html');
  }

  function armReadonly() {
    if (state.readonlyArmed) {
      enterApp();
      return;
    }
    state.readonlyArmed = 1;
    paintChrome();
    clearTimeout(state.readonlyReset);
    state.readonlyReset = setTimeout(() => {
      state.readonlyArmed = 0;
      paintChrome();
    }, 8000);
  }

  // ------------------------------------------------------------ 启动
  function bind() {
    $('#btnAll').addEventListener('click', () => {
      const failed = state.job && state.job.status === 'failed';
      if (failed) {
        startWhat(state.job.what || 'all', state.job.force);
      } else if (coreReady() && !modelReady()) {
        startWhat('model', false);          // 只缺配音模型：别把素材重新跑一遍
      } else {
        startWhat('all', false);
      }
    });
    $('#btnCheck').addEventListener('click', () => startWhat('all', true));
    $('#btnCancel').addEventListener('click', cancelJob);
    $('#btnEnter').addEventListener('click', enterApp);
    $('#btnReadonly').addEventListener('click', armReadonly);
    $('#logToggle').addEventListener('click', toggleLog);
  }

  async function init() {
    buildCards();
    bind();
    await refreshStatus();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
