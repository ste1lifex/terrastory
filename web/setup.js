'use strict';
// 新用户先选要用的功能。下载和更新计划与可单独修复的文件分开。
(function () {
  const DUB = ['runtime', 'model', 'voices'];
  const UI_ORDER = ['reading', 'assets', 'indexes', ...DUB];
  const NUM = { reading: '01', assets: '02', indexes: '03', runtime: '04', model: '05', voices: '06' };
  const TITLES = { reading: '剧情正文', assets: '剧情与演出素材', runtime: '配音运行环境', model: '配音模型', voices: '参考音色', indexes: '本地索引' };
  const SUBTITLE = {
    reading: '多语正文、档案、模组与集成战略',
    assets: '包含正文、演出剧本、立绘、插画、音乐与音效',
    runtime: '独立的 Python 与推理依赖，按需安装',
    model: '生成新配音时使用，收听已有配音无需模型',
    voices: '角色、旁白与 NPC 的参考录音及名称映射',
    indexes: '台词搜索、拼音和有立绘时的缩略图',
  };
  const ACT_LABEL = { reading: '准备正文', assets: '补齐演出', runtime: '安装环境', voices: '下载音色', model: '下载模型', indexes: '建立索引' };
  const READY_ACT = { reading: '更新正文', assets: '更新与修复', runtime: '重新安装', voices: '更新音色', model: '校验模型', indexes: '重建索引' };
  const EST_FALLBACK = { reading: '约 440 MB', assets: '约 8.3 GB', runtime: '约 2.6 GB', voices: '约 205 MB', model: '约 8.3 GB', indexes: '约 30 MB' };
  const PLANS = { reading: ['reading', 'indexes'], core: ['assets', 'indexes'], dub: DUB };
  const params = new URLSearchParams(location.search);
  const initial = history.state?.setupPlan || params.get('plan');
  const fromLibrary = params.get('from') === 'library' || params.has('plan');
  const $ = (sel) => document.querySelector(sel);
  const state = {
    status: null,
    job: null,
    jobTimer: 0,
    statusTimer: 0,
    plan: initial === 'all' ? 'dub' : Object.hasOwn(PLANS, initial) ? initial : null,
    retry: null,
    locked: false,
  };

  // ------------------------------------------------------------ 后端地址
  let initialBase = '';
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
        return String(window.terrastory.apiBase() || initialBase).replace(/\/+$/, '');
      }
    } catch (e) { /* 浏览器模式没有 preload */ }
    return String(window.tsApiBase || initialBase).replace(/\/+$/, '');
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
    if (key === 'reading') return data?.reading || null;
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
    const percent = completed ? 100 : Math.min(99, ji ? pctOf(ji) : pctOf(base));
    const done = ji && ji.done ? ji.done : (base.bytes || 0);
    const total = ji && ji.total ? ji.total : estOf(base);
    const steps = ji && ji.unit === 'steps';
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
    card.querySelector('[data-role="bytes"]').textContent = steps ? done + ' / ' + total + ' 步' : completed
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
      phaseEl.textContent = key === 'reading' && base.count ? base.count.toLocaleString() + ' 条正文' : '';
    } else {
      phaseEl.textContent = '';
    }

    const hint = card.querySelector('[data-role="hint"]');
    const hintText = ji && ji.status === 'failed' && state.job && state.job.hint
      ? state.job.hint : '';
    hint.hidden = !hintText;
    hint.textContent = hintText;

    const act = card.querySelector('[data-role="act"]');
    const blocked = key === 'indexes' && !canRead() && !state.status?.reading?.count;
    act.disabled = !!running || blocked || !state.status || state.locked;
    if (itemStatus === 'running') act.textContent = '进行中…';
    else if (blocked) act.textContent = '先准备正文';
    else if (itemStatus === 'failed') act.textContent = '重试';
    else if (completed) act.textContent = READY_ACT[key];
    else act.textContent = ACT_LABEL[key];
  }

  function ready(key) { return !!itemByKey(state.status, key)?.ready; }
  function canRead() { return state.status?.canRead ?? ready('assets'); }
  function complete(plan) { return PLANS[plan].every(ready); }
  function running() { return ['queued', 'running'].includes(state.job?.status); }
  function estimate(plan) {
    return PLANS[plan].reduce((sum, key) => {
      const item = itemByKey(state.status, key);
      return sum + (item && !item.ready ? Math.max(0, estOf(item) - item.bytes) : 0);
    }, 0);
  }

  function paintDub(plan, busy) {
    const kit = $('#dubKit');
    kit.hidden = plan !== 'dub';
    const status = state.status;
    const engine = status?.engine;
    $('#goGen').hidden = plan !== 'dub' || busy || !status?.dubReady || !status?.reading?.count;
    if (kit.hidden || !status) return;
    $('#engineName').textContent = engine?.title || '本地配音';
    $('#dubSummary').textContent = DUB.filter(ready).length + ' / 3 项已就绪';
    const parts = $('#dubParts');
    parts.replaceChildren();
    for (const key of DUB) {
      const item = itemByKey(status, key);
      const line = document.createElement('div');
      const title = document.createElement('strong');
      title.textContent = TITLES[key] + (key === 'runtime' && engine?.version ? ' v' + engine.version : '');
      const size = document.createElement('span');
      size.textContent = ready(key) ? '已就绪' : item?.estBytes ? '约 ' + fmtBytes(item.estBytes) : EST_FALLBACK[key];
      size.classList.toggle('dub-ok', ready(key));
      const action = document.createElement('button');
      action.type = 'button';
      action.textContent = ready(key) ? READY_ACT[key] : ACT_LABEL[key];
      action.disabled = busy || state.locked;
      action.dataset.part = key;
      action.addEventListener('click', () => onCardAction(key));
      line.append(title, size, action);
      parts.append(line);
    }
    $('#dubDisk').textContent = ready('runtime')
      ? '收听已有配音无需运行环境。'
      : '运行环境解压后约 ' + fmtBytes(engine?.installedBytes || 4.5 * 1024 ** 3) + '，安装时需要额外临时空间。';
    $('#importRuntime').disabled = busy || state.locked || !engine?.downloadBytes;
    $('#quarkRuntime').hidden = !/^https:\/\/pan\.quark\.cn\/s\/[a-zA-Z0-9_-]+(?:\?pwd=[a-zA-Z0-9]+)?$/.test(engine?.mirror || '');
    $('#removeRuntime').hidden = !engine?.managed;
    $('#removeRuntime').disabled = busy || state.locked;
  }

  async function importRuntime(file) {
    if (!file || state.locked || running()) return;
    state.removeError = null;
    state.retry = null;
    // 只将用户选中的原始文件交给本机服务，不信任 URL 查询参数，也不跟随重定向。
    const base = location.protocol === 'file:' ? window.terrastory?.apiBase?.() : location.origin;
    if (!/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\]):\d+$/.test(base || '') || base !== (apiBase() || location.origin)) {
      state.removeError = '请在桌面应用或本机服务中导入。';
    } else if (!/\.zip$/i.test(file.name) || file.size !== state.status?.engine?.downloadBytes) {
      state.removeError = '请选择完整的 ' + state.status.engine.title + ' 配音环境 ZIP（' +
        fmtBytes(state.status.engine.downloadBytes) + '），无需解压。';
    }
    if (state.removeError) return paintAll();
    clearTimeout(state.statusTimer);
    const controller = new AbortController();
    state.importController = controller;
    state.job = { what: 'runtime', label: '导入配音环境', status: 'running',
      phase: '正在读取本地 ZIP，请保持页面打开…', items: {} };
    $('#setupFiles').open = false;
    setLog([]);
    paintAll();
    try {
      const res = await fetch(base + '/api/setup/import-runtime', {
        method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' },
        redirect: 'error', signal: controller.signal,
      });
      const r = await res.json();
      if (!res.ok) throw new Error(r.detail || '无法导入所选文件');
      state.job = { id: r.jobId, what: 'runtime', imported: true, status: 'queued', items: {} };
      startJobPolling();
    } catch (e) {
      state.job = null;
      if (!controller.signal.aborted) state.removeError = e.message;
      await refreshStatus();
    } finally {
      state.importController = null;
      paintAll();
    }
  }

  async function removeRuntime() {
    if (state.locked || running() || !state.status?.engine?.managed) return;
    if (!window.confirm('卸载配音运行环境？模型、参考音色、剧情和已经生成的配音都会保留。')) return;
    state.locked = true;
    state.removeError = null;
    state.retry = null;
    paintAll();
    try {
      await api('/api/setup/remove-runtime', { method: 'POST', body: JSON.stringify({ confirm: state.status.engine.key }) });
      await refreshStatus();
    } catch (e) {
      state.removeError = e.message;
    } finally {
      state.locked = false;
      paintAll();
    }
  }

  function paintAll() {
    UI_ORDER.forEach(paintCard);
    paintChrome();
  }

  function elapsed(job, fallback) {
    const t = Number(job.startedAt || 0);
    const start = t > 0 ? (t < 1e12 ? t * 1000 : t) : fallback;
    return Math.max(0, Math.floor((Date.now() - start) / 1000)) + ' 秒';
  }

  function showResult(text, warning = false) {
    const result = $('#catalogResult');
    result.textContent = text || '';
    result.hidden = !text;
    result.classList.toggle('is-warn', warning);
  }

  function refreshCatalogCheck() {
    state.stopCheck?.();
    showResult('');
    if (!state.status?.canBrowse || running() || state.locked) return;
    state.stopCheck = window.catalogUpdates.check(() => apiBase() + '/api/setup/catalog-check', data => {
      if (data.status === 'checking') return;
      if (data.status === 'failed') return showResult(data.hint || '暂时无法检查更新。本地目录仍可用。', true);
      const offer = window.catalogUpdates.notice(data);
      if (offer) showResult(offer + '。点击「仅更新目录」获取最新列表。');
    });
  }

  function paintProgress() {
    const j = state.job;
    const live = $('#setupLive');
    live.hidden = !running();
    if (live.hidden) return;
    const parts = Object.values(j.items || {});
    const current = parts.find(x => x.status === 'running');
    const step = parts.indexOf(current) + 1;
    const pct = Math.min(99, Math.floor(current?.percent || 0));
    $('#liveTitle').textContent = (step && parts.length > 1 ? step + ' / ' + parts.length + '　' : '') + (current?.phase || j.phase || '开始准备…');
    $('#livePct').textContent = current?.total ? pct + '%' : '';
    $('#liveBar').style.width = pct + '%';
    $('#liveBar').classList.toggle('is-indeterminate', !current?.total);
    const info = [];
    if (j.what === 'catalog') {
      $('#liveTitle').textContent = j.phase || current?.phase || '正在获取剧情目录…';
      info.push('已用 ' + elapsed(j, state.jobStarted));
    }
    if (current?.unit === 'steps') info.push('已完成 ' + current.done + ' / ' + current.total + ' 步');
    else if (current?.total) {
      info.push('本地已有 ' + fmtBytes(current.done) + ' / 约 ' + fmtBytes(current.total));
      if (current.speed > 0) info.push(fmtSpeed(current.speed), fmtEta(current.done, current.total, current.speed));
    }
    $('#liveStats').textContent = info.filter(Boolean).join('　·　');
  }

  // 完整性检查会逐个核对本地文件，只在用户主动检查或选择下载全部表情后运行。
  async function checkPortraits() {
    if (running() || state.locked || !state.status) return;
    const output = $('#portraitStatus');
    state.locked = true;
    state.portraits = null;
    output.textContent = '正在检查本机的立绘和表情…';
    paintAll();
    try {
      const result = await api('/api/setup/portraits');
      const count = item => item.available.toLocaleString() + ' / ' + item.required.toLocaleString();
      output.textContent = '立绘 ' + count(result.character) + '　·　表情 ' + count(result.expression);
      state.portraits = result;
    } catch (e) {
      output.textContent = e.message || '检查未完成，请重试。';
    } finally {
      state.locked = false;
      paintAll();
    }
  }

  function paintChrome() {
    const status = state.status;
    const busy = running();
    const plan = state.plan || 'reading';
    const done = complete(plan);
    const retry = state.retry;
    const enter = $('#btnEnter'), start = $('#btnAll'), cancel = $('#btnCancel');
    const error = $('#setupErr');
    paintDub(plan, busy);
    $('#portraitPlan').hidden = plan !== 'core';
    const faces = $('#withExpressions');
    faces.disabled = $('#checkPortraits').disabled = !status || busy || state.locked;
    const addFaces = plan === 'core' && faces.checked &&
      (!state.portraits || state.portraits.expression.missing > 0 || state.portraits.character.missing > 0);
    const inputs = $('#setupPlans');
    inputs.disabled = !status || busy || state.locked;
    for (const input of inputs.querySelectorAll('input')) {
      const p = input.value, n = estimate(p);
      input.checked = p === plan;
      inputs.querySelector('[data-size="' + p + '"]').textContent = !status ? '正在检查…' :
        complete(p) ? (p === 'core' && addFaces ? '基础素材已就绪' : '已就绪') :
        n ? '约需 ' + fmtBytes(n) + (p === 'core' && addFaces ? '，表情另计' : '') : '检查缺失文件';
    }
    paintProgress();
    cancel.hidden = !busy;
    cancel.disabled = state.job?.phase === '正在取消…' || state.locked;
    cancel.textContent = cancel.disabled ? '正在停止…' : '停止任务';
    const background = busy && (
      (jobItem('indexes')?.status === 'running' && (canRead() || jobItem('reading')?.status === 'done' || jobItem('assets')?.status === 'done'))
      || (status?.reading?.count && DUB.some(key => jobItem(key)?.status === 'running')));
    const browse = status?.canBrowse || canRead();
    // 已有目录时通过主导航切换。首次准备完成后仍提供明确的进入按钮。
    $('#nav').hidden = !browse && !(fromLibrary && !status);
    $('#navStat').textContent = busy ? 'DOWNLOADING' : 'LOCAL · 本地库';
    enter.hidden = !background && (busy || !browse || !state.firstSetup);
    enter.textContent = background ? '先进入阅读' : '进入剧情库';
    $('#welcomeBack').hidden = !status || browse || busy;
    start.hidden = busy || (done && !retry && !addFaces);
    start.disabled = state.locked || !status;
    start.classList.toggle('is-accent', enter.hidden);
    $('#btnCatalog').disabled = !status || busy || state.locked;
    $('#catalogLocal').textContent = window.catalogUpdates.describe(status?.catalog, !browse);
    $('#btnCheck').hidden = busy || !browse || !!retry || plan === 'dub' || !done;
    $('#btnCheck').disabled = state.locked;
    $('#btnCheck').textContent = plan === 'reading' ? '更新正文' : '更新与修复素材';
    const action = plan === 'dub' ? '安装缺少的配音组件' :
      addFaces && ready('assets') ? '补齐立绘与表情' :
      plan === 'reading' && canRead() ? '建立索引' :
      plan === 'core' && canRead() ? '补齐演出素材' : '开始下载';
    start.textContent = !status ? '正在检查…' : retry ? (retry.cancelled ? '继续任务' : '重试') : action;
    $('#setupTitle').textContent = busy ? (state.job.label || '正在准备剧情库') : '下载管理';
    $('#setupSub').textContent = background ? '正文已保存，可先进入阅读。其余任务会在后台继续。' :
      state.importController ? '正在传输配音环境，请保持本页打开。' :
      busy && browse ? '任务在后台继续，可以切换到其他页面。请保持应用开启。' :
      busy ? '保持应用开启。停止后可从已保存的文件继续。' :
      !status ? '正在检查本地文件…' :
      plan === 'dub' ? '只下载配音需要的组件，已有章节和音频可以继续使用。' :
      canRead() ? '已保存 ' + (status.reading?.count || 0).toLocaleString() + ' 条正文。现在就能阅读，也可以继续补充内容。' :
      browse ? '已下载 ' + (status.reading?.count || 0) + ' / ' + (status.reading?.total || status.catalog?.count || 0) + ' 条正文。也可以回到剧情库按章下载。' :
      '这里可以批量下载全库内容，或返回首页挑选需要的章节。';

    const free = status?.disk?.free ?? -1;
    const install = status?.engine?.installedBytes || 0;
    const need = plan === 'dub' && !ready('runtime') ?
      Math.max(estimate(plan) + install - (status?.engine?.downloadBytes || 0),
        install + (status?.engine?.downloadBytes || 0)) : estimate(plan);
    const low = free >= 0 && need > free;
    const disk = $('#setupDisk');
    disk.textContent = free < 0 || busy ? '' : '磁盘可用 ' + fmtBytes(free) + (low ? '，预计还差 ' + fmtBytes(need - free) : '');
    disk.classList.toggle('is-warn', low);
    const note = $('#setupNote');
    note.classList.toggle('is-warn', low && !busy);
    note.textContent = busy ? '下载进度根据已保存文件估算。日志里可以查看具体步骤。' :
      low ? '可改选体积更小的方案，或释放磁盘空间后再试。' :
      retry ? '会继续刚才的任务，已经完成的文件会保留。' :
      plan === 'dub' ? (done ? '组件已就绪。下载章节正文后即可在生成页配音。' : '可分别安装，或一次补齐缺少的组件。中断后可继续下载。') :
      addFaces ? '会复用本机已有的立绘与表情。下载中断后可以继续。' :
      done ? '正文已保存在本机。下次打开会直接进入剧情库。' :
      plan === 'reading' ? '只下载正文，在本机建立搜索索引。无需显卡或配音模型。' :
      plan === 'core' ? '已有正文可以复用。演出可离线回放，无需配音模型。' :
      '播放本机已有配音无需安装组件。';
    error.hidden = !state.removeError && (!retry || retry.cancelled);
    error.textContent = error.hidden ? '' : state.removeError || retry.hint || retry.error || '任务中断，请重试。';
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
      const first = !state.status;
      state.status = data;
      if (first) state.firstSetup = !data.canBrowse && !canRead();
      if (!state.plan) state.plan = ready('assets') ? 'core' : 'reading';
      const active = data.running;
      if (active && (!state.job || state.job.id !== active.id)) {
        state.job = Object.assign({ items: {} }, active);
        state.plan = planFor(active.what);
        if (state.plan === 'core') $('#withExpressions').checked = !!active.withExpressions;
        state.retry = null;
        startJobPolling();
      }
      paintAll();
      return data;
    } catch (e) {
      if (!state.status) $('#welcomeBack').hidden = false;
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
    const id = state.job.id;
    state.jobStarted = Date.now();
    const seq = state.pollSeq;
    const tick = async () => {
      try {
        const job = await api('/api/setup/job/' + encodeURIComponent(id));
        if (state.pollSeq !== seq || state.job?.id !== id) return;
        state.job = job;
        if (job.what === 'core' || job.what === 'assets') $('#withExpressions').checked = !!job.withExpressions;
        setLog(job.logTail);
        if (running()) {
          paintAll();
          state.jobTimer = setTimeout(tick, 800);
          return;
        }
        stopJobPolling();
        const failed = job.status !== 'done';
        if (job.what === 'catalog') {
          if (failed) showResult(job.status === 'cancelled' ? '已停止更新目录。' : (job.hint || job.error || '更新失败，请重试。'), true);
          else showResult(job.hint || '剧情目录已更新。');
        }
        const step = Object.values(job.items || {}).find(it => ['failed', 'cancelled'].includes(it.status));
        if (failed && job.imported && job.status !== 'cancelled') {
          state.removeError = job.hint || job.error || '导入失败，请重新选择环境 ZIP。';
        }
        state.retry = failed && !job.imported && job.what !== 'catalog' ? {
          what: step?.key === 'indexes' && job.what !== 'all' ? 'indexes' : job.what,
          sceneId: job.sceneId, force: !!job.force, hint: job.hint, error: job.error, cancelled: job.status === 'cancelled',
        } : null;
        // 单次任务结束后，以磁盘检查为准，不保留已失效的卡片进度。
        state.job = null;
        await refreshStatus();
        if (!failed && job.withExpressions && state.plan === 'core') await checkPortraits();
      } catch (e) {
        if (state.pollSeq !== seq) return;
        stopJobPolling();
        state.job = null;
        $('#setupSub').textContent = '正在重新连接下载任务…';
        state.statusTimer = setTimeout(refreshStatus, 1500);
      }
    };
    tick();
  }

  function stopJobPolling() {
    state.pollSeq = (state.pollSeq || 0) + 1;
    clearTimeout(state.jobTimer);
  }

  function planFor(what) {
    if (DUB.includes(what) || what === 'all') return 'dub';
    if (what === 'assets') return 'core';
    return PLANS[what] ? what : (state.plan || 'reading');
  }

  async function startWhat(what, force = false, sceneId = '') {
    if (state.locked || running() || !state.status) return;
    clearTimeout(state.statusTimer);
    state.plan = planFor(what);
    state.stopCheck?.();
    showResult('');
    const withExpressions = (what === 'core' || what === 'assets') && $('#withExpressions').checked;
    if (what === 'core' || what === 'assets' || what === 'stage') {
      state.portraits = null;
      $('#portraitStatus').textContent = '';
    }
    state.locked = true;
    state.removeError = null;
    state.retry = null;
    paintAll();
    try {
      const r = await api('/api/setup/start', {
        method: 'POST', body: JSON.stringify({ what, force: !!force, ...(sceneId ? {sceneId} : {}),
          ...(withExpressions ? {withExpressions: true} : {}) }),
      });
      state.job = {
        id: r.jobId, what: r.what || what, force: !!force, status: 'queued', phase: '排队中',
        percent: 0, items: {}, logTail: [],
      };
      state.plan = planFor(state.job.what);
      $('#setupFiles').open = false;
      setLog([]);
      startJobPolling();
    } catch (e) {
      if (what === 'catalog') showResult('未能开始更新目录。' + e.message, true);
      else state.retry = { what, force, sceneId, error: '启动失败，' + e.message };
    } finally {
      state.locked = false;
      paintAll();
    }
  }

  async function cancelJob() {
    if (!running() || state.locked) return;
    if (state.importController) return state.importController.abort();
    const id = state.job.id;
    stopJobPolling();
    state.locked = true;
    paintChrome();
    try {
      await api('/api/setup/job/' + encodeURIComponent(id) + '/cancel', {
        method: 'POST', body: '{}',
      });
    } catch (e) {
      $('#setupNote').textContent = '停止失败，' + e.message;
    } finally {
      state.locked = false;
      startJobPolling();
    }
  }

  function onCardAction(key) {
    if (key === 'indexes' && !canRead() && !state.status?.reading?.count) return;
    startWhat(key === 'assets' ? 'core' : key, ready(key) && key !== 'model');
  }

  function bind() {
    $('#setupPlans').addEventListener('change', e => {
      state.plan = e.target.value;
      window.tsNavigation.remember({ setupPlan: state.plan });
      state.removeError = null;
      state.retry = null;
      paintAll();
    });
    $('#checkPortraits').addEventListener('click', checkPortraits);
    $('#withExpressions').addEventListener('change', paintChrome);
    $('#importRuntime').addEventListener('click', () => $('#runtimeFile').click());
    $('#runtimeFile').addEventListener('change', e => {
      const file = e.target.files[0];
      e.target.value = '';
      importRuntime(file);
    });
    $('#quarkRuntime').addEventListener('click', () => {
      const link = state.status.engine.mirror;
      if (window.terrastory?.openMirror) window.terrastory.openMirror(link);
      else window.open(link, '_blank', 'noopener,noreferrer');
    });
    $('#removeRuntime').addEventListener('click', removeRuntime);
    $('#goGen').href = 'gen.html' + (location.hash.startsWith('#/gen/') ? location.hash : '');
    $('#btnAll').addEventListener('click', () => {
      if (state.retry) return startWhat(state.retry.what, state.retry.force, state.retry.sceneId);
      if (state.plan === 'core' && $('#withExpressions').checked) return startWhat('core');
      if ((state.plan === 'reading' && canRead()) || (state.plan === 'core' && ready('assets')))
        return startWhat('indexes');
      startWhat(state.plan);
    });
    window.catalogUpdates.bind($('#catalogAuto'), refreshCatalogCheck);
    $('#btnCatalog').addEventListener('click', () => startWhat('catalog'));
    $('#btnCheck').addEventListener('click', () => {
      startWhat(state.plan === 'reading' ? 'reading' : 'core', true);
    });
    $('#btnCancel').addEventListener('click', cancelJob);
    $('#btnEnter').addEventListener('click', () => { location.href = 'index.html'; });
    $('#welcomeBack').addEventListener('click', e => {
      if (params.get('from') !== 'welcome' || history.length < 2) return;
      e.preventDefault();
      history.back();
    });
    // 环境 ZIP 传输尚未交给后台时切页会中断。普通下载在后台继续。
    window.addEventListener('beforeunload', e => {
      if (!state.importController) return;
      e.preventDefault();
      e.returnValue = true;
    });
    $('#logToggle').addEventListener('click', toggleLog);
  }

  async function welcome() {
    const start = $('#welcomeCatalog'), note = $('#welcomeStatus');
    const browse = $('#welcomeBrowse'), manage = $('#welcomeBatch');
    const info = $('#welcomeInfo'), auto = $('#catalogAuto');
    manage.href = 'setup.html?from=welcome' + (apiBase() ? '&api=' + encodeURIComponent(apiBase()) : '');
    window.catalogUpdates.bind(auto);
    let local = false, snapshot = false, started = 0;
    function status(text, warning = false) {
      note.classList.toggle('is-warn', warning);
      note.textContent = text;
    }
    function showCatalog(data) {
      local = !!data?.canBrowse;
      snapshot = !local && data?.catalog?.snapshotCount > 0;
      browse.hidden = !local && !snapshot;
      auto.parentElement.hidden = browse.hidden;
      browse.textContent = local ? '进入剧情库' : '浏览内置目录';
      info.textContent = window.catalogUpdates.describe(data?.catalog, snapshot);
      info.hidden = !info.textContent;
      start.textContent = browse.hidden ? '下载目录，挑选故事' : '联网更新目录';
      start.classList.toggle('is-accent', browse.hidden);
      if (snapshot) {
        $('#welcomeIntro').textContent = '直接打开内置目录，先挑一段想读的故事。正文和演出按章联网下载，保存后可离线观看。';
      }
      status(browse.hidden ? '首次获取目录需要联网。正文和演出可以之后再下载。' :
        '联网更新只获取目录，不会下载正文或演出。');
    }
    function lock(busy) {
      start.disabled = busy;
      browse.disabled = busy;
    }
    function enter(hint) {
      if (hint) {
        try { sessionStorage.setItem('ts.catalogResult', hint); } catch { /* 无会话存储时仍可进入。 */ }
      }
      location.replace('index.html');
    }
    browse.onclick = async () => {
      if (local) return enter();
      if (!snapshot) return;
      lock(true);
      status('正在打开内置目录…');
      try {
        await api('/api/setup/catalog-seed', {method: 'POST'});
        enter();
      } catch (e) {
        status(e.message || '未能打开内置目录，请重试或联网更新。', true);
        lock(false);
      }
    };
    async function update(active) {
      lock(true);
      started = Date.now();
      status('正在连接剧情源…');
      try {
        const r = active ? {jobId: active.id} : await api('/api/setup/start', {
          method: 'POST', body: JSON.stringify({what: 'catalog'}),
        });
        if (r.reused && r.what !== 'catalog') { location.replace(manage.href); return; }
        for (;;) {
          const job = await api('/api/setup/job/' + encodeURIComponent(r.jobId));
          if (job.status === 'done') return enter(job.hint || '剧情目录已更新');
          if (!['running', 'queued'].includes(job.status)) {
            throw new Error(job.hint || job.error || '没有取到目录，请稍后重试。');
          }
          status((job.phase || '正在获取剧情目录') + ' · 已用 ' + elapsed(job, started));
          await new Promise(resolve => setTimeout(resolve, 650));
        }
      } catch (e) {
        lock(false);
        start.textContent = '重试下载目录';
        status((e.message || '未能获取目录。') + (snapshot ? ' 可以先浏览内置目录。' : local ? ' 本地目录仍可用。' : ''), true);
      }
    }
    start.onclick = () => update();
    try {
      const data = await api('/api/setup/status?light=1');
      showCatalog(data);
      if (data?.running?.what === 'catalog') return update(data.running);
    } catch {
      start.classList.add('is-accent');
      status('暂时无法读取本机目录，请稍后重试。', true);
    }
    lock(false);
  }

  async function init() {
    // 由库内标签进入时先显示导航，不等待磁盘扫描和后端端口。
    if (fromLibrary && $('#nav')) $('#nav').hidden = false;
    // 返回选章页时 preload 会重新运行，DOMContentLoaded 可能早于主进程推送端口。
    // 从同一主进程获取当前地址，避免把首个请求发给 file:///api/…。
    if (location.protocol === 'file:' && !apiBase() && window.terrastory?.backend?.status) {
      try {
        const {base} = await window.terrastory.backend.status();
        if (/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\]):\d+$/.test(base)) initialBase = base;
      } catch { /* 页面继续显示本地服务状态和重试入口。 */ }
    }
    if ($('#welcome')) { await welcome(); return; }
    buildCards();
    bind();
    await refreshStatus();
    refreshCatalogCheck();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
