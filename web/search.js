'use strict';
/* ============================================================
   泰拉故事 · 全站搜索页（web/search.html）
   ------------------------------------------------------------
   数据：/api/catalog 提供未下载的章节标题，只有本地有正文时才请求
        GET /api/search?q=&category=&lang=&dubbed=&limit=&per_chapter=
        索引由 pipeline/build_search_index.py 生成（data/search_index.json.gz），
        app.py 首次搜索时加载，查询走内存倒排，不扫盘。
   结果：章节名 / 说话人 / 台词片段（命中高亮）/ 跳转回看，不替换续读位置
   ============================================================ */
(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const fmt = (n) => (typeof n === 'number' ? n.toLocaleString('en-US') : n);

  /* ---------------------------------------------------------- 后端地址
     Electron：主进程自己拉起 uvicorn，preload 把 base URL 注入 window.tsApiBase；
     后端重启换端口也能实时拿到（terrastory.apiBase()）。
     浏览器：留空 → 同源 /api（python -m uvicorn app:app + 直接开 web/ 仍可用）。 */
  const BRIDGE = (window.terrastory && window.terrastory.backend) || null;
  const IS_ELECTRON = !!(window.terrastory && window.terrastory.mode === 'electron');
  let LIVE_BASE = String(window.tsApiBase || '').replace(/\/+$/, '');
  function apiBase() {
    try {
      if (window.terrastory && typeof window.terrastory.apiBase === 'function') {
        const v = window.terrastory.apiBase();
        if (v) return String(v).replace(/\/+$/, '');
      }
    } catch { /* 忽略 */ }
    return LIVE_BASE;
  }
  const apiUrl = (p) => apiBase() + p;

  /* 构建进度条 / 后端失败提示的样式（离线可用，不新增外链） */
  (function injectStyle() {
    if (document.getElementById('ts-backend-ui')) return;
    const s = document.createElement('style');
    s.id = 'ts-backend-ui';
    s.textContent = `
      .build-wrap { padding: 44px 6px; max-width: 760px; }
      .build-head { font-size: 22px; letter-spacing: .04em; color: var(--text, #e8e8ee); }
      .build-bar { height: 6px; margin: 16px 0 12px; background: rgba(255,255,255,.08);
        border-radius: 99px; overflow: hidden; }
      .build-bar i { display: block; height: 100%; width: 0; border-radius: 99px;
        background: linear-gradient(90deg, var(--accent, #18d1ff), #8ef0ff);
        box-shadow: 0 0 14px var(--accent, #18d1ff); transition: width .4s var(--ease, ease); }
      .build-meta { font-size: 12px; letter-spacing: .04em; color: var(--text-dim, #9a9aa6); }
      .build-hint { margin-top: 10px; font-size: 12px; color: var(--text-faint, #6c6c78); }
      .backend-fail { max-width: 760px; }
      .backend-fail b { color: var(--accent, #18d1ff); }
      .backend-fail .err { display: block; margin-top: 8px; color: var(--text-dim, #9a9aa6);
        font-size: 12px; line-height: 1.6; }
      .backend-fail button { margin-top: 16px; }
    `;
    document.head.appendChild(s);
  })();

  const S = {
    q: '',
    category: '',
    lang: '',
    dubbed: false,
    timer: null,
    ctrl: null,
    status: null,
    categories: [],
    pendingChapters: [],
    catalogOnly: false,
  };

  let toastTimer = null;
  function toast(msg, ms) {
    const el = $('#toast');
    el.textContent = msg;
    el.hidden = false;
    requestAnimationFrame(() => el.classList.add('show'));
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.classList.remove('show');
      setTimeout(() => { el.hidden = true; }, 380);
    }, ms || 2600);
  }

  /* ---------------------------------------------------------- 高亮 */
  function highlight(text, q, fuzzy) {
    text = String(text == null ? '' : text);
    q = String(q || '');
    if (!q) return esc(text);
    if (fuzzy) {
      const set = new Set(q.toLowerCase().split('').filter((ch) => /[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9]/.test(ch)));
      let out = '';
      for (const ch of text) {
        out += set.has(ch.toLowerCase()) ? `<mark>${esc(ch)}</mark>` : esc(ch);
      }
      return out;
    }
    const low = text.toLowerCase();
    const ql = q.toLowerCase();
    let i = 0;
    let out = '';
    while (i <= low.length) {
      const j = low.indexOf(ql, i);
      if (j < 0) { out += esc(text.slice(i)); break; }
      out += esc(text.slice(i, j)) + `<mark>${esc(text.slice(j, j + ql.length))}</mark>`;
      i = j + ql.length;
    }
    return out;
  }

  /* ---------------------------------------------------------- URL */
  function readHash() {
    const raw = (location.hash || '').replace(/^#\/?/, '');
    const [path, qs] = raw.split('?');
    if (path !== 'search') return null;
    const p = new URLSearchParams(qs || '');
    return {
      q: p.get('q') || '',
      cat: p.get('cat') || '',
      lang: p.get('lang') || '',
      dubbed: p.get('dubbed') === '1',
    };
  }

  function writeHash() {
    const p = new URLSearchParams();
    if (S.q.trim()) p.set('q', S.q.trim());
    if (S.category) p.set('cat', S.category);
    if (S.lang) p.set('lang', S.lang);
    if (S.dubbed) p.set('dubbed', '1');
    const qs = p.toString();
    try {
      history.replaceState(null, '', '#/search' + (qs ? '?' + qs : ''));
    } catch { /* file:// */ }
  }

  /* ---------------------------------------------------------- 筛选 */
  function renderFilters() {
    const box = $('#catFilters');
    const total = S.categories.reduce((n, c) => n + c.count, 0);
    const items = [{ title: '全部', count: total, value: '' }].concat(
      S.categories.map((c) => ({ title: c.title, count: c.count, value: c.title })),
    );
    box.innerHTML = items.map((it) => `
      <button class="filter-item${S.category === it.value ? ' is-on' : ''}" data-cat="${esc(it.value)}">
        <span class="dot"></span>${esc(it.title)}<b>${fmt(it.count)}</b>
      </button>`).join('');
    for (const b of box.querySelectorAll('.filter-item')) {
      b.addEventListener('click', () => {
        S.category = b.dataset.cat || '';
        renderFilters();
        writeHash();
        runSearch();
      });
    }
  }

  /* ---------------------------------------------------------- 状态 */
  function idleHtml() {
    if (S.catalogOnly) {
      return `<div class="search-empty"><span class="big">想找哪一章？</span>
        输入故事名、章节名或关卡编号，例如「孤星」或「CW-ST-1」。<br/>
        打开结果后可以选择下载这一章，下载后就能搜索台词。</div>`;
    }
    return `<div class="search-empty"><span class="big">SEARCH</span>
      输入关键词即可检索 <b>${fmt(
        (S.status && (S.status.docs || (S.status.info && S.status.info.stats.docs))) || 0
      )}</b> 句正文。<br/>
      支持单字 / 双字匹配（「阿梅」「塔妮」）；记不全也行（「赛车天赋」→「赛车的天赋」）。<br/>
      打错字也有救：拼音首字母 / 全拼兜底（keb / keebai → 刻俄柏），会显示「你说的可能是」。<br/>
      结果按命中密度排序，点击直接跳到对应章节的那一句。</div>`;
  }

  function warnHtml(msg, opt) {
    opt = opt || {};
    return `<div class="warn-box">搜索不可用：${esc(msg)}`
      + (opt.retry ? '<br/><button id="retryBackend" class="btn-line" type="button">点此重试</button>' : '')
      + '</div>';
  }

  /* ---------------------------------------------------------- 索引构建进度
     索引由后端自己建（缺失 / 过期 / 章节数变了都会触发）：这里只负责显示
     「正在构建索引 N%…」+ 进度条，建完自动刷新结果，不需要用户跑任何命令。 */
  function buildingHtml(st) {
    st = st || {};
    const pct = Math.max(0, Math.min(100, Number(st.percent) || 0));
    return `<div class="build-wrap">
      <div class="build-head">正在构建索引 ${pct}%…</div>
      <div class="build-bar"><i id="buildFill" style="width:${pct}%"></i></div>
      <div class="build-meta">${esc(st.progress || '正在扫描章节…')}${st.docs ? ` · 已索引 ${fmt(st.docs)} 句` : ''}</div>
      <div class="build-hint">首次启动会在应用内自动建索引，不需要任何命令；建完这里会自动出结果。</div>
    </div>`;
  }

  function showBuilding(st) {
    $('#results').innerHTML = buildingHtml(st);
    $('#qstat').textContent = '构建索引中…';
  }

  function updateBuilding(st) {
    st = st || {};
    const pct = Math.max(0, Math.min(100, Number(st.percent) || 0));
    const head = $('.build-head');
    const fill = $('#buildFill');
    const meta = $('.build-meta');
    if (head) head.textContent = `正在构建索引 ${pct}%…`;
    if (fill) fill.style.width = pct + '%';
    if (meta) meta.textContent = (st.progress || '正在扫描章节…') + (st.docs ? ` · 已索引 ${fmt(st.docs)} 句` : '');
    if ($('#qstat')) $('#qstat').textContent = `构建索引 ${pct}%`;
  }

  function renderStatusNote() {
    const st = S.status || {};
    const note = $('#filterNote');
    const nav = $('#navStat');
    if (S.catalogOnly) {
      note.innerHTML = `目录共 <b>${fmt(S.pendingChapters.length)}</b> 章<br/>下载正文后可搜索台词。`;
      nav.textContent = '本地目录';
    } else if (st.building) {
      if (note) note.innerHTML = `索引构建中 <b>${fmt(Number(st.percent) || 0)}%</b><br/>`
        + `${esc(st.progress || '')}<br/>建完自动刷新，无需操作。`;
      if (nav) nav.textContent = `SEARCH · BUILDING ${Number(st.percent) || 0}%`;
    } else if (st.ready) {
      if (note) note.innerHTML = `已索引 <b>${fmt(Number(st.chapters) || 0)}</b> 章 / <b>${fmt(Number(st.docs) || 0)}</b> 句<br/>`
        + `索引 <b>${Number(st.mb) || 0} MB</b> · ${esc(String(st.builtAt || '').replace('T', ' '))}<br/>`
        + '内存倒排查询，不逐次扫盘。';
      if (nav) nav.textContent = `SEARCH · ${fmt(Number(st.docs) || 0)} LINES`;
    } else if (st.error) {
      if (note) note.innerHTML = `索引不可用：${esc(st.error)}`;
      if (nav) nav.textContent = 'SEARCH · NO INDEX';
    } else {
      if (note) note.textContent = '索引准备中…';
    }
  }

  let buildTimer = null;
  function startBuildPoll() {
    if (buildTimer) return;
    const tick = async () => {
      let st = null;
      try {
        st = await fetch(apiUrl('/api/search/status'), { cache: 'no-store' }).then((r) => r.json());
      } catch { st = null; }
      if (!st) {
        buildTimer = setTimeout(tick, 1200);   // 后端重启中，继续等
        return;
      }
      S.status = st;
      renderStatusNote();
      if (st.building) {
        if ($('.build-wrap')) updateBuilding(st);
        else showBuilding(st);
        buildTimer = setTimeout(tick, 700);
        return;
      }
      buildTimer = null;
      if (st.ready) {
        if (S.q.trim()) runSearch();
        else { $('#results').innerHTML = idleHtml(); $('#qstat').textContent = ''; }
      } else {
        $('#results').innerHTML = warnHtml(
          '索引构建没成功：' + (st.error || st.detail || '未知原因') + '（可以点重试重新构建）',
          { retry: true }
        );
      }
    };
    buildTimer = setTimeout(tick, 200);
  }

  /* ---------------------------------------------------------- 后端失败兜底
     后端起不来时给「可操作的应用内提示」，绝不出现「去命令行跑 xxx」。 */
  function backendFailHtml(st) {
    const reason = (st && (st.error || st.detail))
      || '后端进程没能启动（Python / 依赖 / 端口之一不可用）';
    const logTail = (st && st.errorLog) ? st.errorLog.slice(-2).join(' / ') : '';
    return `<div class="warn-box backend-fail">
      <b>后端启动失败</b>：${esc(reason)}
      ${logTail ? `<span class="err">${esc(logTail)}</span>` : ''}
      <button id="retryBackend" class="btn-line" type="button">点此重试</button>
    </div>`;
  }

  function showBackendFail(st) {
    S.status = Object.assign({}, S.status, { ready: false, building: false, error: (st && st.error) || '' });
    const note = $('#filterNote');
    if (note) note.innerHTML = '后端未就绪，点下方<b>「点此重试」</b>';
    const nav = $('#navStat');
    if (nav) nav.textContent = 'SEARCH · BACKEND DOWN';
    $('#results').innerHTML = backendFailHtml(st);
    const btn = $('#retryBackend');
    if (btn) btn.addEventListener('click', retryBackend);
  }

  async function backendState() {
    if (!BRIDGE) {
      return { state: (apiBase() || !IS_ELECTRON) ? 'ready' : 'failed', base: apiBase() };
    }
    try {
      const st = await BRIDGE.status();
      if (st && st.base) LIVE_BASE = String(st.base).replace(/\/+$/, '');
      return st || { state: 'failed', error: '主进程没有返回后端状态' };
    } catch (e) {
      return { state: 'failed', error: '主进程无响应：' + ((e && e.message) || e) };
    }
  }

  async function retryBackend() {
    const btn = $('#retryBackend');
    if (btn) { btn.disabled = true; btn.textContent = '正在重启后端…'; }
    $('#results').innerHTML = `<div class="warn-box backend-fail"><b>正在重启后端…</b>
      <span class="err">启动中，最长约 60 秒；成功后会自己回到搜索页。</span></div>`;
    if (!BRIDGE) { location.reload(); return; }
    let st = null;
    try { st = await BRIDGE.restart(); } catch (e) {
      st = { state: 'failed', error: String((e && e.message) || e) };
    }
    if (st && st.state === 'ready') {
      if (st.base) LIVE_BASE = String(st.base).replace(/\/+$/, '');
      await start();
      return;
    }
    if (st && st.state === 'starting') { await gate(); return; }
    showBackendFail(st || {});
  }

  /* 等后端就绪：Electron 冷启动时主进程还在拉 uvicorn，页面先显示「正在启动后端…」 */
  async function gate() {
    if (!BRIDGE) return true;                       // 浏览器模式：同源，直接干活
    for (let i = 0; i < 220; i++) {                 // 最长 ~66 秒（主进程 60s 超时）
      const st = await backendState();
      if (st && st.state === 'ready' && st.base) { LIVE_BASE = String(st.base).replace(/\/+$/, ''); return true; }
      if (st && st.state === 'failed') { showBackendFail(st); return false; }
      $('#results').innerHTML = `<div class="build-wrap">
        <div class="build-head">正在启动后端…</div>
        <div class="build-bar"><i style="width:38%"></i></div>
        <div class="build-meta">${esc((st && st.state) === 'starting' ? 'uvicorn 启动中（首次约 3–20 秒）' : '等待主进程…')}</div>
        <div class="build-hint">应用会自动拉起后端，不需要任何命令。</div>
      </div>`;
      await new Promise((r) => setTimeout(r, 400));
    }
    showBackendFail({ error: '后端启动超时（60 秒）' });
    return false;
  }

  /* ---------------------------------------------------------- 拼音建议
     「你说的可能是」：后端在字面命中 <5 时自动跑 pinyin_lookup（见
     terrastory/search.py），这里只负责展示 —— 名字 + 带声调拼音 + 类型。
     点击：干员 / 说话人 → 用真名重新搜；章节 → 直接跳过去。 */
  const KIND_LABEL = { operator: '干员', chapter: '章节', speaker: '说话人' };

  function suggestHtml(d, q) {
    const items = Array.isArray(d.suggest) ? d.suggest : [];
    if (!items.length) return '';
    const why = d.matched
      ? `「${esc(q)}」只有 ${fmt(d.matched)} 条字面命中`
      : `「${esc(q)}」没有直接命中`;
    return `<div class="pn-suggest">
      <div class="pn-head">
        <span class="pn-eyebrow">DID YOU MEAN</span>
        <span class="pn-label">你说的可能是</span>
        <span class="pn-from">${why} · 按拼音 / 首字母兜底</span>
      </div>
      <div class="pn-list">${items.map((s) => `
        <button class="pn-item" type="button"
          data-kind="${esc(s.kind || '')}" data-text="${esc(s.text || '')}"
          data-cid="${esc(s.cid || '')}"
          title="${esc(s.py || '')}${s.ini ? ' / ' + esc(s.ini) : ''} · ${esc(s.by || '')}">
          <span class="pn-name">${esc(s.text)}</span>
          <span class="pn-py">${esc(s.tone || s.py || '')}</span>
          <span class="pn-kind">${esc(KIND_LABEL[s.kind] || s.kind || '')}</span>
        </button>`).join('')}</div>
    </div>`;
  }

  function bindSuggest(box) {
    for (const btn of box.querySelectorAll('.pn-item')) {
      btn.addEventListener('click', () => {
        const kind = btn.dataset.kind || '';
        const text = btn.dataset.text || '';
        const cid = btn.dataset.cid || '';
        if (kind === 'chapter' && cid) {
          location.href = `index.html#/read/${encodeURIComponent(cid)}?review=1`;
          return;
        }
        if (!text) return;
        // 干员 / 说话人：拿真名走现有字面检索，能搜出他说过的台词
        S.q = text;
        $('#q').value = text;
        clearTimeout(S.timer);
        runSearch();
        $('#q').focus();
      });
    }
  }

  function resultHtml(r, q) {
    const href = `index.html#/read/${encodeURIComponent(r.chapterId)}?line=${r.line}&review=1`;
    const badges = [];
    if (r.kind === 'title') badges.push('<span class="result-badge is-title">标题命中</span>');
    if (r.dubbed) {
      const a = r.audioStatus;
      const text = a?.total ? (a.count === a.total ? '全章已配齐' : '本章部分配音') : '本章有配音';
      badges.push('<span class="result-badge is-dub">' + text + '</span>');
    }
    if (r.fuzzy) badges.push('<span class="result-badge">宽松</span>');
    const spk = r.kind === 'title' ? '标题' : (r.speaker || '旁白');
    const spkHtml = r.speakerHit ? highlight(spk, q, false) : esc(spk);
    const cat = [r.category, r.chapter, r.tag].filter(Boolean).map(esc).join(' · ');
    return `<a class="result" href="${esc(href)}" title="临时回看，不更新阅读进度">
      <div class="result-top">
        <span class="result-title">${highlight(r.title, q, !!r.fuzzy)}</span>
        <span class="result-cat">${cat}</span>
        ${badges.join('')}
      </div>
      <div class="result-line">
        <span class="result-spk" title="${esc(spk)}">${spkHtml}</span>
        <span class="result-text">${highlight(r.snippet, q, !!r.fuzzy)}</span>
      </div>
      <div class="result-foot">
        <span>${r.kind === 'title' ? '章节' : `第 ${fmt(Number(r.line) + 1)} 句`}</span>
        ${r.occ ? `<span>命中 ${r.occ} 次</span>` : ''}

      </div>
    </a>`;
  }

  // 已下载的标题由正文索引返回。其余章节直接查目录，打开结果不触发下载。
  function catalogMatches(q) {
    if (S.dubbed) return [];
    const key = q.toLowerCase();
    const matches = S.pendingChapters.filter(ch =>
      (!S.category || S.category === ch.category) && (!S.lang || ch.langs.includes(S.lang))
      && ch.key.includes(key));
    // CW-ST-1 应排在 CW-ST-10 之前，同级沿用目录顺序。
    const exact = ch => ch.tag.split('·', 1)[0].trim().toLowerCase() === key;
    return matches.sort((a, b) => Number(exact(b)) - Number(exact(a)));
  }

  function catalogHtml(matches, q) {
    if (!matches.length) return '';
    const rows = matches.slice(0, 80);
    const more = matches.length > rows.length ? ` · 显示前 ${rows.length} 章，可缩小搜索范围` : '';
    return `<div class="res-head"><span class="n">目录匹配 <b>${fmt(matches.length)}</b> 章${more}</span></div>`
      + rows.map(ch => `<a class="result" href="index.html#/read/${encodeURIComponent(ch.id)}">
        <div class="result-top">
          <span class="result-title">${highlight(ch.title, q)}</span>
          <span class="result-cat">${[ch.category, ch.group, ch.tag].filter(Boolean).map(t => highlight(t, q)).join(' · ')}</span>
          <span class="result-badge">正文未下载</span>
        </div>
      </a>`).join('');
  }

  function renderResults(d, q) {
    const box = $('#results');
    const matches = catalogMatches(q);
    const sug = d ? suggestHtml(d, q) : '';
    const head = d?.results.length ? `<div class="res-head">
      <span class="n"><b>${fmt(d.matched)}</b> 处命中 · 显示 ${fmt(d.results.length)} 条</span>
      <span class="t">${d.fuzzy ? '精确匹配无结果 → 已按字序宽松匹配' : '按命中密度排序'} · ${d.tookMs} ms</span>
    </div>` : '';
    const local = d ? d.results.map(r => resultHtml(r, q)).join('') : '';
    const empty = `<div class="search-empty"><span class="big">未找到匹配结果</span>
      没有找到「${esc(q)}」。试试更短的关键词，或取消筛选。<br/>台词搜索仅覆盖已下载的正文。</div>`;
    box.innerHTML = sug + (local || matches.length ? head + local + catalogHtml(matches, q) : empty);
    const counts = [];
    if (d && (local || !matches.length)) counts.push(`本地 ${fmt(d.matched)} 处`);
    if (matches.length || !d) counts.push(`目录 ${fmt(matches.length)} 章`);
    else counts.push(`${d.tookMs}ms`);
    $('#qstat').textContent = counts.join(' · ');
    bindSuggest(box);
    box.scrollTop = 0;
  }

  /* ---------------------------------------------------------- 请求 */
  async function runSearch() {
    const q = S.q.trim();
    writeHash();
    if (!S.catalogOnly && !S.status) return;  // 启动完成时使用最新输入
    if (S.ctrl) S.ctrl.abort();
    if (S.status?.building) return;  // 轮询结束后自动刷新
    if (!q) {
      $('#qstat').textContent = '';
      $('#results').innerHTML = idleHtml();
      return;
    }
    if (S.catalogOnly) {
      renderResults(null, q);
      return;
    }
    S.ctrl = new AbortController();
    $('#results').innerHTML = '<div class="search-loading">检索中…</div>';
    const p = new URLSearchParams({ q, limit: '60', per_chapter: '2' });
    if (S.category) p.set('category', S.category);
    if (S.lang) p.set('lang', S.lang);
    if (S.dubbed) p.set('dubbed', 'true');
    try {
      const r = await fetch(apiUrl('/api/search?' + p.toString()), { signal: S.ctrl.signal, cache: 'no-store' });
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        throw new Error(d.error || d.detail || ('HTTP ' + r.status));
      }
      const d = await r.json();
      if (d && d.building) {          // 索引正在建：显示进度条 + 轮询，不算错误
        S.status = Object.assign({}, S.status, {
          building: true,
          percent: d.percent || 0,
          progress: d.progress || '',
          docs: (d.docs || 0) || ((S.status && S.status.docs) || 0),
          ready: false,
        });
        renderStatusNote();
        showBuilding(d);
        startBuildPoll();
        return;
      }
      renderResults(d, q);
    } catch (e) {
      if (e.name === 'AbortError') return;
      $('#qstat').textContent = '查询失败';
      $('#results').innerHTML = warnHtml(e.message || String(e), { retry: IS_ELECTRON });
      const btn = $('#retryBackend');
      if (btn) btn.addEventListener('click', retryBackend);
    }
  }

  function schedule() {
    clearTimeout(S.timer);
    S.timer = setTimeout(runSearch, 200);
  }

  /* ---------------------------------------------------------- 启动 */
  function bindEvents() {
    $('#q').addEventListener('input', (e) => {
      if (S.ctrl) S.ctrl.abort();
      S.q = e.target.value;
      writeHash(); // 切页比检索防抖更快时，后退也能恢复输入
      $('#qstat').textContent = S.q.trim() ? '…' : '';
      schedule();
    });
    $('#q').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { clearTimeout(S.timer); runSearch(); }
      if (e.key === 'Escape') { e.target.value = ''; S.q = ''; runSearch(); }
    });
    $('#langFilter').addEventListener('change', (e) => {
      S.lang = e.target.value;
      writeHash();
      runSearch();
    });
    $('#dubbedOnly').addEventListener('change', (e) => {
      S.dubbed = !!e.target.checked;
      writeHash();
      runSearch();
    });
    document.addEventListener('keydown', (e) => {
      const t = e.target;
      if (e.key === '/' && !(t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA'))) {
        e.preventDefault();
        $('#q').focus();
      }
    });
  }

  async function start() {
    S.status = null;
    S.catalogOnly = false;
    S.categories = [];
    S.pendingChapters = [];
    try {
      const r = await fetch(apiUrl('/api/catalog'), { cache: 'no-store' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const cat = await r.json();
      let localCount = 0;
      for (const c of cat.categories || []) {
        let n = 0;
        for (const g of c.groups || []) {
          for (const ch of g.chapters || []) {
            if (!ch.id) continue;
            n++;
            if (ch.hasScene !== false) { localCount++; continue; }
            S.pendingChapters.push({
              id: ch.id, title: ch.title || ch.id, tag: ch.tag || '',
              category: c.title, group: g.title, langs: ch.langs || ['zh'],
              key: [g.title, ch.title, ch.tag].join(' ').toLowerCase(),
            });
          }
        }
        if (n) S.categories.push({ title: c.title, count: n });
      }
      S.catalogOnly = localCount === 0 && S.pendingChapters.length > 0;
    } catch { /* 分类读不到不影响搜索；下面索引状态会给出结论 */ }
    renderFilters();
    if (S.catalogOnly) {
      $('.search-title .sub').textContent = '故事 / 章节 / 关卡编号';
      $('#q').placeholder = '搜索故事名、章节名或关卡编号';
      renderStatusNote();
      return runSearch();
    }

    // 索引状态：ready / building / 构建失败 三种，都由后端报告
    let st = null;
    let lastErr = '';
    for (let i = 0; i < 5; i++) {
      try {
        const r = await fetch(apiUrl('/api/search/status'), { cache: 'no-store' });
        if (!r.ok) {
          let detail = '';
          try { const d = await r.json(); detail = d.error || d.detail || ''; } catch { /* 非 JSON */ }
          throw new Error(detail || ('HTTP ' + r.status));
        }
        st = await r.json();
        break;
      } catch (e) {
        lastErr = (e && e.message) || String(e);
        await new Promise((r) => setTimeout(r, 600));
      }
    }
    if (!st) {
      const bs = await backendState();
      if (bs && bs.state === 'failed') { showBackendFail(bs); return; }
      showBackendFail({
        error: '索引状态接口没有响应：' + (lastErr || '未知错误'),
      });
      return;
    }
    S.status = st;
    renderStatusNote();

    if (st.building) {                 // 冷启动：索引自己在建 → 进度条 + 自动刷新
      showBuilding(st);
      startBuildPoll();
      return;
    }
    if (S.q.trim()) runSearch();
    else $('#results').innerHTML = idleHtml();
  }

  async function boot() {
    const h = readHash();
    if (h) {
      S.q = h.q;
      S.category = h.cat;
      S.lang = h.lang;
      S.dubbed = h.dubbed;
      $('#q').value = S.q;
      $('#langFilter').value = S.lang;
      $('#dubbedOnly').checked = S.dubbed;
    }
    bindEvents();
    const ok = await gate();
    if (!ok) return;
    try {
      await start();
    } catch (e) {
      $('#results').innerHTML = warnHtml('页面初始化失败：' + ((e && e.message) || e), { retry: IS_ELECTRON });
      const btn = $('#retryBackend');
      if (btn) btn.addEventListener('click', retryBackend);
    }
  }

  // 验收/调试钩子
  window.__tsSearch = {
    state: S,
    search: (q) => {
      if (typeof q === 'string') { S.q = q; $('#q').value = q; }
      clearTimeout(S.timer);
      return runSearch();
    },
    setCategory: (c) => { S.category = c || ''; renderFilters(); return runSearch(); },
    setDubbed: (v) => { S.dubbed = !!v; $('#dubbedOnly').checked = S.dubbed; return runSearch(); },
  };

  boot();
})();
