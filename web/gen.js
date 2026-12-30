'use strict';
/* ============================================================
   泰拉故事 · 配音生成页（web/gen.html）
   ------------------------------------------------------------
   左侧：按分类/活动分组的章节（只列 data/library/scene 里已镜像的）
   右侧：角色 → 音色映射 + 生成进度
   后端：POST /api/cast/<id>   说话人清单 / 音色列表 / 现有配音分布
         POST /api/dub/<id>    {cast, limit, force} → jobId
         GET  /api/jobs/<id>   轮询进度 / POST /api/jobs/<id>/cancel 取消
   ============================================================ */
(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const fmt = (n) => (typeof n === 'number' ? n.toLocaleString('en-US') : n);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  /* ---------------------------------------------------------- 后端地址
     Electron：主进程自己拉起 uvicorn，preload 注入 base URL（后端重启换端口
     也能实时拿到）；浏览器：留空 → 同源 /api。生成页的 /api/* 都走 apiUrl()。 */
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

  (function injectStyle() {
    if (document.getElementById('ts-backend-ui')) return;
    const s = document.createElement('style');
    s.id = 'ts-backend-ui';
    s.textContent = `
      .backend-fail { max-width: 720px; }
      .backend-fail b { color: var(--accent, #18d1ff); }
      .backend-fail .err { display: block; margin-top: 8px; color: var(--text-dim, #9a9aa6);
        font-size: 12px; line-height: 1.6; }
      .backend-fail button { margin-top: 16px; }
    `;
    document.head.appendChild(s);
  })();

  const WHY = {
    operator: '立绘对应干员 · voice_for',
    'operator-by-name': '无名立绘按名字反查 · voice_for',
    npc: '未收录角色 · 走 NPC 兜底',
    narration: '无说话人 · 旁白',
    choice: '选项文本 · 固定 _npc',
    override: '本次自定义',
  };

  const S = {
    tree: [],
    flat: [],
    openCats: new Set(),
    sceneId: null,
    cast: null,
    mapping: {},
    defaults: {},
    rows: [],
    busy: false,
    jobId: null,
    timer: null,
    voices: null,
    lastJob: null,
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

  async function api(url, opt) {
    const r = await fetch(apiUrl(url), opt);
    if (!r.ok) {
      let msg = 'HTTP ' + r.status;
      try {
        const d = await r.json();
        msg = d.error || d.detail || msg;
      } catch { /* 非 JSON */ }
      throw new Error(msg);
    }
    return r.json();
  }

  const postJson = (url, body) => api(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });

  /* ---------------------------------------------------------- 后端兜底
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
    $('#panel').hidden = true;
    const box = $('#empty');
    box.hidden = false;
    box.innerHTML = backendFailHtml(st);
    const btn = $('#retryBackend');
    if (btn) btn.addEventListener('click', retryBackend);
    $('#chapStat').textContent = '后端未就绪';
    const nav = $('#navStat');
    if (nav) nav.textContent = 'DUB · BACKEND DOWN';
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
    $('#chapStat').textContent = '正在重启后端…';
    $('#empty').hidden = false;
    $('#panel').hidden = true;
    $('#empty').innerHTML = `<div class="page-empty"><div class="big">RESTART</div>
      <div>正在重启后端…最长约 60 秒，成功后自动载入目录。</div></div>`;
    if (!BRIDGE) { location.reload(); return; }
    let st = null;
    try { st = await BRIDGE.restart(); } catch (e) {
      st = { state: 'failed', error: String((e && e.message) || e) };
    }
    if (st && st.state === 'ready') {
      if (st.base) LIVE_BASE = String(st.base).replace(/\/+$/, '');
      await loadCatalog();
      return;
    }
    if (st && st.state === 'starting') { const ok = await gate(); if (ok) await loadCatalog(); return; }
    showBackendFail(st || {});
  }

  /* 等后端就绪：Electron 冷启动时主进程还在拉 uvicorn */
  async function gate() {
    if (!BRIDGE) return true;
    for (let i = 0; i < 220; i++) {
      const st = await backendState();
      if (st && st.state === 'ready' && st.base) { LIVE_BASE = String(st.base).replace(/\/+$/, ''); return true; }
      if (st && st.state === 'failed') { showBackendFail(st); return false; }
      $('#chapStat').textContent = '正在启动后端…';
      $('#empty').innerHTML = `<div class="page-empty"><div class="big">Booting</div>
        <div>应用正在自动拉起后端（${esc((st && st.errorLog && st.errorLog.slice(-1)[0]) || 'uvicorn 启动中，首次约 3–20 秒')}）…</div></div>`;
      await new Promise((r) => setTimeout(r, 400));
    }
    showBackendFail({ error: '后端启动超时（60 秒）' });
    return false;
  }

  /* ---------------------------------------------------------- 目录 */
  function buildTree(cat) {
    S.tree = [];
    S.flat = [];
    for (const c of cat.categories || []) {
      const groups = [];
      for (const g of c.groups || []) {
        const chapters = (g.chapters || []).filter((ch) => ch.hasScene);
        if (!chapters.length) continue;
        groups.push({ title: g.title, chapters });
        for (const ch of chapters) {
          S.flat.push({
            id: ch.id, title: ch.title, tag: ch.tag || '', group: g.title,
            category: c.title, hasAudio: !!ch.hasAudio, audioStatus: ch.audioStatus,
          });
        }
      }
      if (!groups.length) continue;
      S.tree.push({
        title: c.title,
        key: c.key,
        groups,
        count: groups.reduce((n, g) => n + g.chapters.length, 0),
      });
    }
    // 默认展开第一个分类（通常是主线）
    if (!S.openCats.size && S.tree.length) S.openCats.add(S.tree[0].title);
    const withAudio = S.flat.filter((c) => c.hasAudio).length;
    $('#chapStat').textContent = `已下载 ${fmt(S.flat.length)} 章 · 有配音 ${fmt(withAudio)} 章`;
    $('#navStat').textContent = `DUB · ${S.flat.length} CHAPTERS`;
  }

  function chapButton(ch, extraClass) {
    const b = document.createElement('button');
    b.className = 'tree-chap' + (ch.id === S.sceneId ? ' is-cur' : '') + (extraClass ? ' ' + extraClass : '');
    b.dataset.id = ch.id;
    b.title = `${ch.title} · ${ch.id}`;
    const a = ch.audioStatus;
    const status = a?.total ? (a.count === a.total ? '已配齐' : `部分 ${a.count}/${a.total}`) : '有配音';
    b.innerHTML = `${esc(ch.title)}${ch.hasAudio ? ` <span class="tid" style="display:inline;color:var(--accent-dim)">${esc(status)}</span>` : ''}`
      + `<span class="tid">${esc(ch.id)}</span>`;
    b.addEventListener('click', () => selectScene(ch.id));
    return b;
  }

  function renderList() {
    const q = ($('#chapQ').value || '').trim().toLowerCase();
    const box = $('#chapList');
    box.innerHTML = '';
    if (q) {
      const hits = S.flat.filter((c) => `${c.title} ${c.group} ${c.tag} ${c.id}`.toLowerCase().includes(q));
      if (!hits.length) {
        box.appendChild(Object.assign(document.createElement('div'), { className: 'tree-empty', textContent: '没有匹配的章节' }));
        return;
      }
      const head = Object.assign(document.createElement('div'), { className: 'tree-group', textContent: `匹配 ${hits.length} 章` });
      box.appendChild(head);
      for (const c of hits.slice(0, 200)) box.appendChild(chapButton(c));
      return;
    }
    for (const cat of S.tree) {
      const open = S.openCats.has(cat.title);
      const head = document.createElement('button');
      head.className = 'tree-cat';
      head.innerHTML = `<span class="caret">${open ? '−' : '+'}</span><span>${esc(cat.title)}</span><b>${fmt(cat.count)}</b>`;
      head.addEventListener('click', () => {
        if (open) S.openCats.delete(cat.title); else S.openCats.add(cat.title);
        renderList();
      });
      box.appendChild(head);
      if (!open) continue;
      for (const g of cat.groups) {
        const gt = Object.assign(document.createElement('div'), { className: 'tree-group', textContent: g.title });
        box.appendChild(gt);
        for (const ch of g.chapters) box.appendChild(chapButton(ch));
      }
    }
  }

  function markCurrent() {
    for (const b of document.querySelectorAll('.tree-chap')) {
      b.classList.toggle('is-cur', b.dataset.id === S.sceneId);
    }
    const cur = document.querySelector('.tree-chap.is-cur');
    if (cur) cur.scrollIntoView({ block: 'center' });
  }

  /* ---------------------------------------------------------- 章节面板 */
  let selection = 0;
  async function selectScene(id, opt) {
    opt = opt || {};
    if (!id) return;
    if (S.busy) {
      toast('正在生成，等这一轮结束再切换章节');
      return;
    }
    const request = ++selection;
    S.sceneId = id;
    S.mapping = {};
    S.defaults = {};
    S.voices = null;
    S.lastJob = null;
    VoicePicker.close();
    Portrait.hide();
    localStorage.setItem('ts.gen.scene', id);
    if (opt.hash !== false) {
      try { history.replaceState(history.state, '', '#/gen/' + encodeURIComponent(id)); } catch { /* file:// */ }
    }
    $('#dubSetup').href = 'setup.html?plan=dub#/gen/' + encodeURIComponent(id);
    markCurrent();
    const panel = $('#panel');
    $('#empty').hidden = true;
    panel.hidden = false;
    panel.innerHTML = '<div class="page-empty"><div class="big">…</div><div>正在读取章节与音色…</div></div>';
    try {
      const d = await postJson('/api/cast/' + encodeURIComponent(id), { lang: 'zh' });
      if (request !== selection) return;
      S.cast = d;
      for (const r of d.speakers) {
        S.mapping[r.speaker] = r.voice;
        S.defaults[r.speaker] = (d.defaultVoices && d.defaultVoices[r.speaker]) || r.voice;
      }
      renderPanel();
      document.title = `${d.title} · 配音生成 · 泰拉故事`;
    } catch (e) {
      if (request !== selection) return;
      panel.innerHTML = `<div class="warn-box backend-fail"><b>读取章节失败</b>：${esc(e.message || e)}`
        + (IS_ELECTRON ? '<button id="retryBackend" class="btn-line" type="button">点此重试</button>' : '')
        + '</div>';
      const btn = $('#retryBackend');
      if (btn) btn.addEventListener('click', retryBackend);
    }
  }

  function headHtml() {
    const d = S.cast;
    const audio = d.audio;
    const dist = audio && Object.keys(audio.voices || {}).length
      ? Object.entries(audio.voices).map(([v, n]) => `<span class="v">${esc(v)} <b>× ${fmt(n)}</b></span>`).join('')
      : '<span class="hint">尚未生成配音</span>';
    const meta = [
      `<span class="chip">总句数 <b>${fmt(d.total)}</b></span>`,
      `<span class="chip ${audio ? 'is-hot' : ''}">已生成 <b>${fmt(audio ? audio.count : 0)}</b> / ${fmt(d.total)}</span>`,
      `<span class="chip">音色 <b>${d.usedVoices.length}</b></span>`,
    ];
    if (audio && audio.totalDur) meta.push(`<span class="chip">音频 <b>${fmt(audio.totalDur)}</b>s</span>`);
    if (audio && audio.generatedAt) meta.push(`<span class="chip">上次 <b>${esc(String(audio.generatedAt).replace('T', ' '))}</b></span>`);
    return `
      <div class="crumbs">${esc(d.category || '')}<span class="sep">/</span>${esc(d.chapter || '')}</div>
      <h2 class="panel-title">${esc(d.title)}</h2>
      <div class="panel-id">${esc(d.sceneId)}</div>
      <div class="meta-row">${meta.join('')}</div>
      <div class="dist">${dist}</div>`;
  }

  function voiceList() {
    if (S.voices) return S.voices;
    const used = new Set(S.cast.usedVoices || []);
    const arr = (S.cast.voiceOptions || []).slice().sort((a, b) => {
      if (a.npc !== b.npc) return a.npc ? -1 : 1;
      const an = a.name || '', bn = b.name || '';
      return an.localeCompare(bn, 'zh') || a.id.localeCompare(b.id);
    });
    S.voices = arr.map((v, i) => {
      const name = v.name || '';
      const official = v.official || '';
      // 后端目前只给 id/name/official；这里补一个规范 label（同 UI 展示），
      // 让「char_4235_thumpy · 塔妮（珊比）」这种整条粘贴也能命中。
      const label = v.label || `${v.id} · ${name}${official && official !== name ? `（${official}）` : ''}`;
      return {
        id: v.id,
        name,
        official,
        label,
        npc: !!v.npc,
        inScene: used.has(v.id),
        // 预先小写化，过滤时不再重复做（420 条 × 每次输入）
        _k: i,
        _nl: name.toLowerCase(),
        _ol: official.toLowerCase(),
        _story: (v.story || '').toLowerCase(),
        _id: String(v.id || '').toLowerCase(),
        _label: label.toLowerCase(),
      };
    });
    return S.voices;
  }

  /* ---------------------------------------------------------- 音色搜索下拉
     420 个音色靠原生 <select> 翻不完，换成自绘浮层：
       .cast-row 里只放一个 trigger；面板是 document.body 下的单例
       （position:fixed，不会被 .page-main 的 overflow 裁掉），同一时刻只开一个。
     过滤：输入防抖 90ms，匹配 id / 中文名 / 官方名 / label；排序按
       「中文名精确 > 前缀 > 包含 > 官方名 > id > label」，即中文名优先。
     键盘：↑/↓ 移动、Enter 选中、Esc 关闭、Home/End、PageUp/PageDown；
       过滤后自动落到第一项；点面板外关闭。
  */
  const VoicePicker = (function () {
    const TABS = [
      { key: 'all', label: '全部', title: '全部音色' },
      { key: 'scene', label: '本剧', title: '本剧出现的角色（quick filter）' },
      { key: 'operator', label: '干员', title: '干员音色' },
      { key: 'npc', label: 'NPC', title: 'NPC / 旁白兜底音色' },
    ];
    const D = { root: null, input: null, list: null, tabs: null, count: null };
    let owner = null;       // 当前打开的 picker
    let items = [];         // 当前数据源（已排序 + 预计算）
    let view = [];          // 过滤后的显示列表
    let viewEls = [];       // 与 view 同序的 DOM
    let active = -1;
    let scope = 'all';
    let q = '';
    let timer = null;
    let boundGlobal = false;

    const clamp = (n, a, b) => Math.max(a, Math.min(b, n));

    function hl(text, needle) {
      const s = String(text == null ? '' : text);
      const n = String(needle || '');
      if (!n) return esc(s);
      const lower = s.toLowerCase();
      const nl = n.toLowerCase();
      let out = '';
      let i = 0;
      let idx = lower.indexOf(nl);
      while (idx !== -1) {
        out += esc(s.slice(i, idx)) + '<mark>' + esc(s.slice(idx, idx + n.length)) + '</mark>';
        i = idx + n.length;
        idx = lower.indexOf(nl, i);
      }
      return out + esc(s.slice(i));
    }

    /* 中文名命中优先：0 精确 / 1 前缀 / 2 包含；官方名 3-4；id 5；label 6 */
    function scoreOf(v, ql) {
      if (!ql) return 0;
      const n = v._nl;
      if (n === ql) return 0;
      if (n.startsWith(ql)) return 1;
      if (n.includes(ql)) return 2;
      const o = v._ol;
      if (o) {
        if (o === ql || o.startsWith(ql)) return 3;
        if (o.includes(ql)) return 4;
      }
      // 剧情里的称呼（塔妮/小大厨/万笙笙）只参与搜索，不显示
      const st = v._story;
      if (st) {
        if (st === ql) return 2;
        if (st.startsWith(ql)) return 4;
        if (st.includes(ql)) return 6;
      }
      if (v._id.includes(ql)) return 5;
      if (v._label.includes(ql)) return 7;
      return -1;
    }

    function build() {
      if (D.root) return D.root;
      const root = document.createElement('div');
      root.className = 'vp-panel';
      root.hidden = true;
      root.setAttribute('role', 'dialog');
      root.setAttribute('aria-label', '选择参考音色');
      root.innerHTML =
        '<div class="vp-search"><span class="vp-si" aria-hidden="true">⌕</span>'
        + '<input class="vp-input" type="text" role="combobox" aria-expanded="true"'
        + ' aria-autocomplete="list" autocomplete="off" spellcheck="false"'
        + ' placeholder="搜索音色：中文名 / 官方名 / id" />'
        + '<span class="vp-k">ESC</span></div>'
        + '<div class="vp-tabs" role="tablist"></div>'
        + '<div class="vp-list" role="listbox" aria-label="音色"></div>'
        + '<div class="vp-foot"><span class="vp-count"></span>'
        + '<span>↑↓ 移动 · Enter 选中 · Esc 关闭</span></div>';
      document.body.appendChild(root);
      D.root = root;
      D.input = root.querySelector('.vp-input');
      D.list = root.querySelector('.vp-list');
      D.tabs = root.querySelector('.vp-tabs');
      D.count = root.querySelector('.vp-count');
      D.tabs.innerHTML = TABS.map((t) =>
        `<button type="button" class="vp-tab" role="tab" data-scope="${t.key}" title="${esc(t.title)}">`
        + `${t.label}<b>0</b></button>`).join('');

      D.tabs.addEventListener('click', (e) => {
        const b = e.target.closest('.vp-tab');
        if (!b) return;
        scope = b.dataset.scope;
        render();
        D.input.focus();
      });
      D.input.addEventListener('input', () => {
        // 防抖 90ms（要求 80–120ms）；Enter 会先 flush 再选，不会漏按键
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => { timer = null; q = D.input.value; render(); }, 90);
      });
      D.input.addEventListener('keydown', onKey);
      D.list.addEventListener('mousedown', (e) => {
        if (e.target.closest('.vp-opt')) e.preventDefault();   // 保住 input 焦点
      });
      D.list.addEventListener('click', (e) => {
        const pl = e.target.closest('[data-play]');
        if (pl) { e.preventDefault(); e.stopPropagation(); preview(pl.dataset.play, pl); return; }
        const opt = e.target.closest('.vp-opt');
        if (opt) pick(opt.dataset.id);
      });
      D.list.addEventListener('mousemove', (e) => {
        const opt = e.target.closest('.vp-opt');
        if (!opt) return;
        const i = opt._i;
        if (typeof i === 'number' && i !== active) setActive(i, false);
      });
      return root;
    }

    function bindGlobal() {
      if (boundGlobal) return;
      boundGlobal = true;
      document.addEventListener('mousedown', (e) => {
        if (!owner) return;
        if (D.root.contains(e.target) || owner.trigger.contains(e.target)) return;
        closePanel();
      }, true);
      window.addEventListener('resize', () => { if (owner) place(); });
      window.addEventListener('scroll', (e) => {
        if (!owner) return;
        if (D.root.contains(e.target)) return;   // 面板内部滚动，不重算
        place();                                 // 页面滚动时面板跟随 trigger
      }, true);
    }

    /* 试听参考音色：同一条 Audio 复用，切歌先停；按钮上给个短暂状态 */
    let _pv = null, _pvBtn = null;
    function stopPreview() {
      if (_pv) _pv.pause();
      if (_pvBtn) _pvBtn.classList.remove('is-playing');
      _pv = null;
      _pvBtn = null;
    }
    function preview(id, btn) {
      const same = _pvBtn === btn;
      stopPreview();
      if (same) return;
      const url = apiUrl(`/api/voice/${encodeURIComponent(id)}/preview`);
      const a = new Audio(url);
      _pv = a; _pvBtn = btn;
      btn.classList.add('is-playing');
      const finish = () => { if (_pv === a) stopPreview(); };
      a.addEventListener('ended', finish);
      a.addEventListener('error', finish);
      a.play().catch(finish);
    }

    function optHtml(v, i, needle) {
      const cur = owner && v.id === owner.value ? ' is-cur' : '';
      const badge = v.npc ? 'NPC' : (v.inScene ? '本剧' : '');
      const off = v.official && v.official !== v.name
        ? `<span class="vp-ooff">${hl(v.official, needle)}</span>` : '';
      return `<button type="button" class="vp-opt${cur}" role="option" id="vp-opt-${i}"`
        + ` data-id="${esc(v.id)}" aria-selected="${cur ? 'true' : 'false'}">`
        + `<span class="vp-oid">${hl(v.id, needle)}</span>`
        + `<span class="vp-onm">${hl(v.name || '（无名）', needle)}</span>`
        + off
        + `<span class="vp-play" data-play="${esc(v.id)}" title="试听这个音色" aria-label="试听">▶</span>`
        + (badge ? `<span class="vp-badge">${badge}</span>` : '')
        + '</button>';
    }

    function render() {
      stopPreview();
      build();
      const raw = q.trim();
      const ql = raw.toLowerCase();
      const out = [];
      for (const v of items) {
        if (scope === 'scene' && !v.inScene) continue;
        if (scope === 'operator' && v.npc) continue;
        if (scope === 'npc' && !v.npc) continue;
        const s = scoreOf(v, ql);
        if (s < 0) continue;
        out.push({ v, s });
      }
      if (ql) out.sort((a, b) => (a.s - b.s) || (a.v._k - b.v._k));
      view = out.map((x) => x.v);
      viewEls = [];
      D.list.scrollTop = 0;
      if (!view.length) {
        D.list.innerHTML = `<div class="vp-empty">没有匹配「${esc(raw)}」的音色</div>`;
      } else {
        D.list.innerHTML = view.map((v, i) => optHtml(v, i, raw)).join('');
        viewEls = Array.prototype.slice.call(D.list.children);
        for (let i = 0; i < viewEls.length; i++) viewEls[i]._i = i;
      }
      const nOp = items.filter((v) => !v.npc).length;
      const counts = {
        all: items.length, scene: items.filter((v) => v.inScene).length,
        operator: nOp, npc: items.length - nOp,
      };
      for (const b of D.tabs.children) {
        const on = b.dataset.scope === scope;
        b.classList.toggle('is-on', on);
        b.setAttribute('aria-selected', on ? 'true' : 'false');
        const c = b.querySelector('b');
        if (c) c.textContent = counts[b.dataset.scope] || 0;
      }
      D.count.textContent = `${view.length} / ${items.length} 音色`;
      active = -1;
      setActive(view.length ? 0 : -1, false);
      if (owner) place();   // 过滤后条目变少 → 面板跟着收短（仍是最多 320）
    }

    function setActive(i, scrollIt) {
      if (!view.length) { active = -1; return; }
      i = clamp(i, 0, view.length - 1);
      const prev = viewEls[active];
      if (prev) prev.classList.remove('is-active');
      active = i;
      const el = viewEls[i];
      if (!el) return;
      el.classList.add('is-active');
      if (scrollIt !== false) {
        const lt = D.list.scrollTop;
        const lb = lt + D.list.clientHeight;
        const et = el.offsetTop;
        const eb = et + el.offsetHeight;
        if (et < lt) D.list.scrollTop = et;
        else if (eb > lb) D.list.scrollTop = eb - D.list.clientHeight;
      }
      D.input.setAttribute('aria-activedescendant', el.id);
    }

    function move(d) {
      if (!view.length) return;
      setActive((active < 0 ? (d > 0 ? -1 : 0) : active) + d);
    }

    function flush() {
      if (!timer) return;
      clearTimeout(timer);
      timer = null;
      q = D.input.value;
      render();
    }

    function onKey(e) {
      const k = e.key;
      if (k === 'ArrowDown') { e.preventDefault(); move(1); }
      else if (k === 'ArrowUp') { e.preventDefault(); move(-1); }
      else if (k === 'PageDown') { e.preventDefault(); move(8); }
      else if (k === 'PageUp') { e.preventDefault(); move(-8); }
      else if (k === 'Home') { e.preventDefault(); setActive(0); }
      else if (k === 'End') { e.preventDefault(); setActive(view.length - 1); }
      else if (k === 'Enter') { e.preventDefault(); flush(); pickActive(); }
      else if (k === 'Escape') { e.preventDefault(); closePanel(true); }
      else if (k === 'Tab') { closePanel(); }
    }

    function pickActive() {
      if (active < 0 || !view[active]) { closePanel(true); return; }
      pick(view[active].id);
    }

    function pick(id) {
      const p = owner;
      if (!p) return;
      p.setValue(id);
      if (typeof p.onPick === 'function') p.onPick(id);
      closePanel(true);
    }

    /* 面板定位：默认向下；下方放不下就向上弹，列表最高 320px。
       fixed + 上下锚点，窗口再小也不会顶出视口。 */
    function place() {
      if (!owner || !D.root) return;
      const r = owner.trigger.getBoundingClientRect();
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      const gap = 6;
      const pad = 8;
      const root = D.root;
      const w = clamp(Math.max(r.width, 340), 260, vw - pad * 2);
      root.style.width = Math.round(w) + 'px';
      root.style.left = Math.round(clamp(r.left, pad, Math.max(pad, vw - w - pad))) + 'px';
      const want = clamp(view.length * 28 + 12, 44, 320);
      D.list.style.maxHeight = '320px';
      const chromeH = root.offsetHeight - D.list.offsetHeight;   // 搜索/标签/脚注
      const availBelow = vh - r.bottom - gap - pad;
      const availAbove = r.top - gap - pad;
      const need = chromeH + Math.min(want, 160);   // 能露出几条才算「放得下」
      let down;
      if (availBelow >= chromeH + want) down = true;          // 下方能完整放下
      else if (availAbove >= chromeH + want) down = false;    // 上方能完整放下
      else if (availBelow >= need && availBelow >= availAbove) down = true;
      else if (availAbove >= need && availAbove > availBelow) down = false;
      else down = availBelow >= availAbove;                   // 都放不下，用大的一侧
      const avail = down ? availBelow : availAbove;
      D.list.style.maxHeight = Math.round(clamp(avail - chromeH, 60, want)) + 'px';
      if (down) {
        root.style.top = Math.round(r.bottom + gap) + 'px';
        root.style.bottom = 'auto';
      } else {
        root.style.top = 'auto';
        root.style.bottom = Math.round(vh - r.top + gap) + 'px';
      }
    }

    function closePanel(restore) {
      stopPreview();
      const p = owner;
      if (!p) return;
      owner = null;
      if (timer) { clearTimeout(timer); timer = null; }
      p.trigger.classList.remove('is-open');
      p.el.classList.remove('is-open');
      p.trigger.setAttribute('aria-expanded', 'false');
      if (D.root) {
        D.root.hidden = true;
        D.root.classList.remove('is-open');
      }
      if (restore) {
        try { p.trigger.focus({ preventScroll: true }); } catch { /* older engine */ }
      }
    }

    function openFor(p) {
      build();
      bindGlobal();
      if (owner && owner !== p) closePanel(false);
      owner = p;
      items = p.items || [];
      scope = 'all';
      q = '';
      if (timer) { clearTimeout(timer); timer = null; }
      D.input.value = '';
      p.trigger.classList.add('is-open');
      p.el.classList.add('is-open');
      p.trigger.setAttribute('aria-expanded', 'true');
      D.root.hidden = false;
      D.root.classList.add('is-open');
      render();
      // 没搜索时默认落在当前音色上，翻列表不迷路
      if (p.value) {
        const i = view.findIndex((v) => v.id === p.value);
        if (i > 0) setActive(i, true);
      }
      place();
      try { D.input.focus({ preventScroll: true }); } catch { D.input.focus(); }
      D.input.select();
    }

    function toggle(p) {
      if (owner === p) closePanel(true);
      else openFor(p);
    }

    function create(opts) {
      opts = opts || {};
      const wrap = document.createElement('div');
      wrap.className = 'vp';
      const trigger = document.createElement('button');
      trigger.type = 'button';
      trigger.className = 'vp-trigger';
      trigger.setAttribute('aria-haspopup', 'listbox');
      trigger.setAttribute('aria-expanded', 'false');
      trigger.setAttribute('aria-label', (opts.label || '音色') + '：打开音色搜索');
      trigger.innerHTML = '<span class="vp-cur"></span><span class="vp-caret" aria-hidden="true">▾</span>';
      wrap.appendChild(trigger);
      const p = {
        el: wrap,
        trigger,
        items: opts.items || [],
        onPick: opts.onPick || null,
        disabled: false,
        value: '',
        setValue(v) {
          let it = p.items.find((x) => x.id === v);
          if (!it) it = p.items.find((x) => x.id === '_npc') || p.items[0] || null;
          p.value = it ? it.id : '';
          const cur = trigger.querySelector('.vp-cur');
          if (!it) { cur.innerHTML = `<i>${esc(v || '')}</i>`; return; }
          const off = it.official && it.official !== it.name ? `（${it.official}）` : '';
          cur.innerHTML = `<i>${esc(it.id)}</i>${esc(it.name || '（无名）')}${esc(off)}`;
          trigger.title = `${it.id} · ${it.name || '（无名）'}${off}`;
        },
        setDisabled(b) {
          p.disabled = !!b;
          trigger.disabled = p.disabled;
          if (p.disabled && owner === p) closePanel();
        },
        open() { openFor(p); },
        close() { if (owner === p) closePanel(); },
      };
      p.setValue(opts.value || '');
      trigger.addEventListener('click', (e) => {
        e.preventDefault();
        if (p.disabled) return;
        toggle(p);
      });
      trigger.addEventListener('keydown', (e) => {
        if (p.disabled) return;
        if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggle(p);
        }
      });
      return p;
    }

    return { create, close: () => closePanel() };
  })();

  /* ---------------------------------------------------------- 立绘浮层
     角色列表里全是「工程部干员」「好心的路人」「？？？」这种剧本标签，光看名字
     对不上是谁。在**角色名**上悬停（或键盘 focus）→ 出这个说话人在**本章**的立绘。

     反查走后端 /api/portrait/<sceneId>/<speaker>：以章节为作用域，同一个标签换一章
     可能就是另一个人，所以不能只按名字全局查。scope 三种：
       scene  = 本章台词行里的 speakerArt（可信）
        none   = 真的没有，浮层只说明原因，不出图

     交互细节：
       - hover 稳定 120ms 才发请求（防抖）：鼠标划过整列角色不会打一串请求；
         同一 (章, 说话人) 只查一次，结果缓存在 CACHE 里。
       - 卡片固定高 220、宽按立绘比例（后端带 w/h，<img> 先写死宽高，图没到也不抖）。
       - 跟随鼠标；靠视口右缘/下缘会翻到左侧/上方，最后再 clamp 一次，绝不溢出。
       - 出场 opacity 0→1 + translateY(4px→0)，120ms ease-out —— 和搜索页滑轨气泡一致。
  */
  const Portrait = (function () {
    const SHOW_DELAY = 120;     // hover 稳定多久才发请求
    const GAP = 14;             // 卡片与鼠标/元素的间距
    const PAD = 10;             // 离视口边缘至少留这么多
    const CACHE = new Map();    // "scene|speaker" → Promise<{sprite,...}>
    const REQ = [];             // 真发出去的请求（验收用：快速划过时应 ≤5 条）
    const D = { card: null, media: null, img: null, ph: null, name: null, src: null, alt: null };
    const clamp = (n, a, b) => Math.max(a, Math.min(b, n));

    let owner = null;     // { el, spec, kb } 当前显示中的那一行
    let pending = null;   // { el, spec } 已排队、还没到 120ms 的
    let timer = null;
    let hideTimer = null;
    let seq = 0;          // 请求/显示序号：迟到的响应不许覆盖新的
    let mx = 0; let my = 0;
    let bound = false;

    const SRC_TEXT = {
      scene: (r) => `本章立绘 · ${r.lines} 句`,
      'name-map': () => '本章无立绘 · 按角色名反查',
    };

    function build() {
      if (D.card) return D.card;
      const card = document.createElement('div');
      card.className = 'pt-card';
      card.hidden = true;
      card.setAttribute('role', 'tooltip');
      card.innerHTML =
        '<div class="pt-media"><img class="pt-img" alt="" hidden /><span class="pt-ph">…</span></div>'
        + '<div class="pt-body"><div class="pt-name"></div>'
        + '<div class="pt-src"></div><div class="pt-alt" hidden></div></div>';
      document.body.appendChild(card);
      D.card = card;
      D.media = card.querySelector('.pt-media');
      D.img = card.querySelector('.pt-img');
      D.ph = card.querySelector('.pt-ph');
      D.name = card.querySelector('.pt-name');
      D.src = card.querySelector('.pt-src');
      D.alt = card.querySelector('.pt-alt');
      D.img.addEventListener('load', () => {
        D.img.classList.add('is-on');
        D.ph.hidden = true;
      });
      D.img.addEventListener('error', () => {
        D.img.hidden = true;
        D.ph.hidden = false;
        D.ph.textContent = '缩略图未生成';
      });
      return card;
    }

    function bindGlobal() {
      if (bound) return;
      bound = true;
      // 立刻开始记录指针位置：等第一次 mouseover 再绑就晚了，浮层会拿 (0,0) 定位
      document.addEventListener('mousemove', onMove, { passive: true });
      window.addEventListener('resize', () => { if (owner) place(); });
      // 页面/面板滚动后锚点就变了，直接收起，别让浮层飘在别处
      window.addEventListener('scroll', () => { if (owner) hide(); }, true);
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && owner) hide();
      }, true);
    }

    function onMove(e) {
      mx = e.clientX;
      my = e.clientY;
      if (owner && !owner.kb) place();
    }

    function specOf(el) {
      const row = el.closest('.cast-row');
      if (!row || !S.sceneId) return null;
      return {
        scene: S.sceneId,
        speaker: el.dataset.speaker || '',
        name: el.dataset.name || (el.textContent || '').trim(),
      };
    }

    function mediaSize(w, h) {
      D.media.style.width = Math.round(w) + 'px';
      D.media.style.height = Math.round(h) + 'px';
    }

    /* 定位：跟随鼠标（键盘 focus 时贴元素）；越界先翻转，最后兜底 clamp。
       卡片是 position:fixed 挂在 body 下，不受 .page-main 的 overflow 影响。 */
    function place() {
      const card = D.card;
      if (!owner || !card || card.hidden) return;
      const cw = card.offsetWidth;
      const ch = card.offsetHeight;
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      let x; let y; let flip = false;
      if (owner.kb) {
        const r = owner.el.getBoundingClientRect();
        x = r.right + GAP;
        y = r.top - 8;
        if (x + cw > vw - PAD) { x = r.left - GAP - cw; flip = true; }
        if (y + ch > vh - PAD) y = vh - PAD - ch;
      } else {
        x = mx + GAP;
        y = my + 18;
        if (x + cw > vw - PAD) { x = mx - GAP - cw; flip = true; }
        if (y + ch > vh - PAD) y = my - ch - 12;
      }
      x = clamp(x, PAD, Math.max(PAD, vw - cw - PAD));
      y = clamp(y, PAD, Math.max(PAD, vh - ch - PAD));
      card.style.left = Math.round(x) + 'px';
      card.style.top = Math.round(y) + 'px';
      card.classList.toggle('is-flip', flip);
    }

    function open(el, spec, kb) {
      build();
      bindGlobal();
      clearTimeout(hideTimer);
      const my_ = ++seq;
      owner = { el, spec, kb: !!kb };
      D.card.hidden = false;
      D.card.classList.remove('is-on');
      D.img.hidden = true;
      D.img.classList.remove('is-on');
      D.img.removeAttribute('src');
      D.name.textContent = spec.name;
      D.src.textContent = '读取立绘…';
      D.alt.hidden = true;
      D.alt.innerHTML = '';
      D.ph.hidden = false;
      D.ph.textContent = '载入中…';
      mediaSize(220, 220);
      place();
      requestAnimationFrame(() => { if (my_ === seq && owner) D.card.classList.add('is-on'); });
      load(el, spec, my_);
    }

    function load(el, spec, my_) {
      const key = spec.scene + '|' + spec.speaker;
      let p = CACHE.get(key);
      if (!p) {
        p = api('/api/portrait/' + encodeURIComponent(spec.scene)
          + '/' + encodeURIComponent(spec.speaker));
        CACHE.set(key, p);
        REQ.push(key);
        p.catch(() => CACHE.delete(key));   // 失败不缓存，下次还能重试
      }
      p.then((res) => {
        if (my_ !== seq || !owner || owner.el !== el) return;
        render(res, spec);
      }).catch(() => {
        if (my_ !== seq || !owner || owner.el !== el) return;
        D.ph.hidden = false;
        D.ph.textContent = '查询失败';
        D.src.textContent = '立绘查询失败（不影响配音生成）';
        place();
      });
    }

    function render(res, spec) {
      if (!res || !res.sprite) {
        D.img.hidden = true;
        D.ph.hidden = false;
        D.ph.textContent = '无立绘';
        D.src.textContent = '本章没有这个说话人的立绘记录 · 不做推测（旁白 / 选项 / 画外音）';
        D.alt.hidden = true;
        place();
        return;
      }
      const w = res.w || 220;
      const h = res.h || 220;
      mediaSize(w, h);
      D.ph.hidden = false;
      D.ph.textContent = '载入中…';
      const img = D.img;
      img.hidden = false;
      img.classList.remove('is-on');
      img.width = w;
      img.height = h;
      img.alt = '立绘：' + (spec.name || res.speaker || '');
      img.src = apiUrl(res.url);
      const text = (SRC_TEXT[res.via] || SRC_TEXT.scene)(res);
      D.src.textContent = `${res.sprite} · ${text}`;
      const others = res.others || [];
      if (others.length) {
        const minis = others.slice(0, 4).map((o) => `<img class="pt-mini" src="${esc(apiUrl(o.url))}"`
          + ` width="34" height="34" alt="${esc(o.sprite)}" title="${esc(o.sprite)} · ${o.lines} 句" />`).join('');
        D.alt.hidden = false;
        D.alt.innerHTML = `<span class="pt-alt-k">本章另有 ${others.length} 个立绘</span>${minis}`;
      } else if ((res.aliases || []).length) {
        D.alt.hidden = false;
        D.alt.innerHTML = `<span class="pt-alt-k">同立绘：${esc(res.aliases.join('、'))}</span>`;
      } else {
        D.alt.hidden = true;
      }
      place();
    }

    function clearTimer() {
      if (timer) { clearTimeout(timer); timer = null; }
    }

    function schedule(el, x, y) {
      if (owner && owner.el === el) return;
      if (pending && pending.el === el) return;
      const spec = specOf(el);
      if (!spec) return;
      // 鼠标坐标直接取自 mouseover 事件：监听器是懒绑的，第一次 hover 时
      // 全局 mousemove 可能还没跑过，不能指望 mx/my 已经有值
      if (typeof x === 'number' && typeof y === 'number') { mx = x; my = y; }
      clearTimer();
      pending = { el, spec, x, y };
      // 只在 hover 稳定 SHOW_DELAY 后才请求：划过列表时不发一堆请求
      timer = setTimeout(() => {
        timer = null;
        const p = pending;
        pending = null;
        if (p) {
          if (typeof p.x === 'number') { mx = p.x; my = p.y; }
          open(p.el, p.spec, false);
        }
      }, SHOW_DELAY);
    }

    function focus(el) {
      const spec = specOf(el);
      if (!spec) return;
      clearTimer();
      pending = null;
      open(el, spec, true);
    }

    function hide() {
      clearTimer();
      pending = null;
      seq++;
      owner = null;
      if (!D.card || D.card.hidden) return;
      D.card.classList.remove('is-on');
      clearTimeout(hideTimer);
      hideTimer = setTimeout(() => {
        if (!owner && D.card) D.card.hidden = true;
      }, 140);
    }

    function cancel(el) {
      if (pending && pending.el === el) { clearTimer(); pending = null; }
      if (owner && owner.el === el) hide();
    }

    bindGlobal();   // 页面一加载就开始跟踪指针，别等第一次悬停

    return {
      schedule, focus, cancel, hide,
      // 验收钩子：真发出去的 (章|说话人) 列表、当前是否在显示、卡片位置
      requests: () => REQ.slice(),
      state: () => (owner
        ? { speaker: owner.spec.speaker, scene: owner.spec.scene, kb: owner.kb }
        : null),
      rect: () => {
        if (!D.card || D.card.hidden) return null;
        const r = D.card.getBoundingClientRect();
        return { x: r.left, y: r.top, w: r.width, h: r.height,
          vw: window.innerWidth, vh: window.innerHeight,
          flip: D.card.classList.contains('is-flip'),
          on: D.card.classList.contains('is-on'),
          dbg: { mx, my, kb: !!(owner && owner.kb), cw: D.card.offsetWidth, ch: D.card.offsetHeight } };
      },
      clearCache: () => CACHE.clear(),
    };
  })();

  function renderCastRows() {
    const box = $('#castRows');
    VoicePicker.close();
    Portrait.hide();
    box.innerHTML = '';
    S.rows = [];
    const voices = voiceList();
    for (const r of S.cast.speakers) {
      const row = document.createElement('div');
      row.className = 'cast-row' + (r.narration ? ' is-narr' : '');
      row.dataset.speaker = r.speaker;
      const name = r.narration ? '旁白（无说话人的句子）' : (r.choice ? '选择项' : r.speaker);
      row.innerHTML = `
        <div class="who"><div class="nm" tabindex="0" data-speaker="${esc(r.speaker)}" data-name="${esc(name)}">${esc(name)}</div>
          <div class="why">${esc(WHY[r.why] || r.why || '')}</div></div>
        <div class="cnt">${fmt(r.count)}<i>${fmt(r.chars)} 字</i></div>
        <div class="vp-cell"></div>
        <button class="row-redo" type="button" title="只用这个角色的句子重新生成"
          data-redo="${esc(r.speaker)}">重配</button>`;
      const picker = VoicePicker.create({
        items: voices,
        value: S.mapping[r.speaker] || r.voice,
        label: name,
        onPick: (id) => {
          S.mapping[r.speaker] = id;
          updateDirty();
        },
      });
      row.querySelector('.vp-cell').appendChild(picker.el);
      S.rows.push({ row, picker, sel: picker, spec: r });
      box.appendChild(row);
    }
    // 立绘浮层：事件代理在容器上，一次绑定覆盖所有行（行是每次渲染重建的）
    box.addEventListener('mouseover', (e) => {
      const nm = e.target.closest('.nm');
      if (nm && box.contains(nm)) Portrait.schedule(nm, e.clientX, e.clientY);
    });
    box.addEventListener('mouseout', (e) => {
      const nm = e.target.closest('.nm');
      if (nm && !(e.relatedTarget && nm.contains(e.relatedTarget))) Portrait.cancel(nm);
    });
    box.addEventListener('focusin', (e) => {
      const nm = e.target.closest('.nm');
      if (nm && box.contains(nm)) Portrait.focus(nm);
    });
    box.addEventListener('focusout', (e) => {
      const nm = e.target.closest('.nm');
      if (nm) Portrait.cancel(nm);
    });
    updateDirty();
  }

  function currentOverrides() {
    const out = {};
    for (const r of S.cast ? S.cast.speakers : []) {
      const v = S.mapping[r.speaker];
      const d = S.defaults[r.speaker] || r.voice;
      if (v && v !== d) out[r.speaker] = v;
    }
    return out;
  }

  function updateDirty() {
    let changed = 0;
    let affected = 0;
    for (const it of S.rows) {
      const v = S.mapping[it.spec.speaker];
      const d = S.defaults[it.spec.speaker] || it.spec.voice;
      const on = !!v && v !== d;
      it.row.classList.toggle('is-changed', on);
      if (on) { changed++; affected += it.spec.count; }
    }
    const hint = $('#castDirty');
    if (!hint) return;
    hint.textContent = changed
      ? `已改 ${changed} 个角色 · 影响 ${fmt(affected)} 句（未点“生成”前不会写盘）`
      : '全部使用默认音色';
    hint.classList.toggle('is-warn', changed > 0);
  }

  function resetCast() {
    VoicePicker.close();
    for (const r of S.cast.speakers) S.mapping[r.speaker] = S.defaults[r.speaker] || r.voice;
    for (const it of S.rows) {
      it.picker.setValue(S.mapping[it.spec.speaker] || it.spec.voice);
    }
    updateDirty();
    toast('已重置为默认音色');
  }

  function renderPanel() {
    const panel = $('#panel');
    VoicePicker.close();
    panel.innerHTML = `
      <div class="panel">
        <div id="panelHead"></div>
        <div class="section-title">角色 → 音色 <span class="sub">CAST OVERRIDE</span></div>
        <div class="cast-head"><span>说话人</span><span>句数</span><span>参考音色（${fmt((S.cast.voiceOptions || []).length)} 个可选）</span></div>
        <div id="castRows"></div>
        <div class="cast-actions">
          <button id="resetCast" class="btn-line">重置为默认</button>
          <span id="castDirty" class="hint"></span>
        </div>
        <div class="gen-box">
          <div class="gen-opts">
            <label class="check"><input type="radio" name="genmode" value="fill" checked /> 只补未生成的</label>
            <label class="check"><input type="radio" name="genmode" value="force" /> 强制重生成</label>
            <label class="check">本次最多
              <input id="genLimit" class="num" type="number" min="0" step="1" value="0" />
              句 <span class="hint">0 = 全部</span></label>
          </div>
          <div class="gen-actions">
            <button id="genBtn" class="btn-fill">开始生成</button>
            <button id="cancelBtn" class="btn-line" disabled>取消</button>
            <button id="delAudio" class="btn-line btn-danger">删除本章配音</button>
            <span id="genHint" class="hint"></span>
          </div>
          <div class="prog" id="prog" hidden>
            <div class="prog-bar"><i id="progFill"></i></div>
            <div class="prog-meta"><span id="progText">等待开始…</span><span id="phase"></span></div>
            <pre class="log" id="log"></pre>
          </div>
        </div>
      </div>`;
    $('#panelHead').innerHTML = headHtml();
    renderCastRows();
    attachRunningJob();
    $('#resetCast').addEventListener('click', resetCast);
    $('#genBtn').addEventListener('click', startGen);
    if (S.needModel) {
      $('#genBtn').textContent = '安装配音组件';
      $('#genHint').textContent = '先安装缺少的配音组件。已生成的音频可以照常收听。';
    }
    $('#cancelBtn').addEventListener('click', cancelGen);
    $('#delAudio').addEventListener('click', deleteAudio);
    // 逐行「重配」：事件代理挂在容器上（renderPanel 里没有 box 这个局部变量）
    $('#castRows').addEventListener('click', (e) => {
      const b = e.target.closest('[data-redo]');
      if (b) redoSpeaker(b.dataset.redo, b);
    });
  }

  async function reloadHead() {
    // 按请求时的章节更新，避免慢请求覆盖新选中的章节。
    const id = S.sceneId;
    try {
      const d = await postJson('/api/cast/' + encodeURIComponent(S.sceneId), {
        lang: 'zh', cast: currentOverrides(),
      });
      if (id !== S.sceneId) return;
      S.cast = d;
      const info = { hasAudio: d.hasAudio, audioStatus: { count: d.audio?.count || 0, total: d.audio?.expectedTotal ?? null } };
      const entry = S.flat.find(c => c.id === id);
      if (entry) Object.assign(entry, info);
      for (const cat of S.tree) for (const g of cat.groups) {
        const ch = g.chapters.find(c => c.id === id);
        if (ch) Object.assign(ch, info);
      }
      $('#chapStat').textContent = `已镜像 ${fmt(S.flat.length)} 章 · 有配音 ${fmt(S.flat.filter(c => c.hasAudio).length)} 章`;
      renderList();
      markCurrent();
      $('#panelHead').innerHTML = headHtml();
      for (const r of d.speakers) {
        if (S.mapping[r.speaker] === undefined) S.mapping[r.speaker] = r.voice;
        if (S.defaults[r.speaker] === undefined) S.defaults[r.speaker] = r.voice;
      }
      updateDirty();
    } catch { /* 头部刷新失败不影响主流程 */ }
  }

  /* ---------------------------------------------------------- 生成 */
  function genButtons() {
    const busy = S.busy;
    $('#genBtn').disabled = busy;
    $('#genBtn').textContent = busy ? '生成中…' : S.needModel ? '安装配音组件' : '开始生成';
    $('#cancelBtn').disabled = !busy;
    $('#delAudio').disabled = busy;
    for (const btn of document.querySelectorAll('.row-redo')) btn.disabled = busy;
    for (const r of document.querySelectorAll('input[name=genmode], #genLimit, #resetCast')) r.disabled = busy;
    for (const it of S.rows) it.picker.setDisabled(busy);
  }

  /* 只重配一个角色：走 --only-speakers，其余句子原样保留 */
  async function redoSpeaker(speaker, btn) {
    if (S.busy || !S.sceneId || !speaker) return;
    if (S.needModel) { location.href = 'setup.html?plan=dub' + location.hash; return; }
    const cast = currentOverrides();
    S.busy = true;
    genButtons();
    if (btn) { btn.disabled = true; btn.textContent = '提交中'; }
    $('#prog').hidden = false;
    $('#progFill').style.width = '0%';
    $('#progText').textContent = `只重配「${speaker}」…`;
    $('#phase').textContent = '';
    $('#log').textContent = '';
    try {
      const res = await postJson('/api/dub/' + encodeURIComponent(S.sceneId), {
        cast, lang: 'zh', onlySpeakers: [speaker],
      });
      S.jobId = res.jobId;
      $('#phase').textContent = res.reused ? '接管已在运行的任务…' : `排队中（仅 ${speaker}）`;
      toast(`已提交：只重配「${speaker}」`);
      poll();
    } catch (e) {
      S.busy = false;
      genButtons();
      toast('提交失败：' + (e.message || e), 6000);
    } finally {
      if (btn) { btn.disabled = S.busy; btn.textContent = '重配'; }
    }
  }

  /* 删除本章配音（wav + index.json），素材不动 */
  async function deleteAudio() {
    if (!S.sceneId || S.busy) return;
    const n = (S.cast && S.cast.total) || 0;
    if (!confirm(`确定删除这一章的全部配音吗？\n\n会删掉 data/audio/${S.sceneId}/ 下所有文件，`
                 + `素材和音色设置不受影响。\n下次「只补未生成的」会从头生成。`)) return;
    try {
      const r = await api('/api/audio/' + encodeURIComponent(S.sceneId), { method: 'DELETE' });
      toast(r.files ? `已删除 ${r.files} 个文件（${(r.deleted / 1048576).toFixed(1)} MB）` : '本来就没有配音');
      await reloadHead();
    } catch (e) {
      toast('删除失败：' + (e.message || e), 6000);
    }
  }

  async function startGen() {
    if (S.busy || !S.sceneId) return;
    if (S.needModel) { location.href = 'setup.html?plan=dub' + location.hash; return; }
    const mode = (document.querySelector('input[name=genmode]:checked') || {}).value || 'fill';
    const limit = Math.max(0, parseInt($('#genLimit').value, 10) || 0);
    const cast = currentOverrides();
    S.busy = true;
    genButtons();
    $('#prog').hidden = false;
    $('#progFill').style.width = '0%';
    $('#progText').textContent = '提交任务…';
    $('#phase').textContent = '';
    $('#log').textContent = '';
    $('#genHint').textContent = cast && Object.keys(cast).length
      ? `携带 ${Object.keys(cast).length} 个自定义音色`
      : '使用默认音色';
    try {
      const res = await postJson('/api/dub/' + encodeURIComponent(S.sceneId), {
        cast, limit, force: mode === 'force', lang: 'zh',
      });
      S.jobId = res.jobId;
      $('#phase').textContent = res.reused ? '接管已在运行的任务…' : '排队中…';
      toast(res.reused ? '该章已有任务，正在接管进度' : '已提交生成任务');
      poll();
    } catch (e) {
      S.busy = false;
      genButtons();
      $('#progText').textContent = '启动失败';
      $('#phase').textContent = e.message || String(e);
      toast('启动失败：' + (e.message || e), 4200);
    }
  }

  function renderJob(d) {
    S.lastJob = d;
    const total = Number(d.total) || 0;
    const done = Number(d.done) || 0;
    const pct = total ? Math.min(100, (done / total) * 100) : 0;
    $('#progFill').style.width = pct.toFixed(1) + '%';
    $('#progText').textContent = total
      ? `本次 ${done}/${total} 句（${pct.toFixed(0)}%）`
      : '等待第一句输出…';
    const phase = d.phase || d.status || '';
    $('#phase').textContent = phase + (d.status === 'running' ? '…' : '');
    const log = $('#log');
    const lines = (d.logTail || []).join('\n');
    log.textContent = lines;
    log.scrollTop = log.scrollHeight;
  }

  /* 切页/刷新回来后重新接上正在跑的任务：后端 JOBS 还在，页面不该当成「没了」 */
  let _attachSeq = 0;
  async function attachRunningJob() {
    if (!S.sceneId || S.busy) return;
    const seq = ++_attachSeq;
    let d;
    try {
      d = await api('/api/jobs?scene=' + encodeURIComponent(S.sceneId));
    } catch { return; }
    if (seq !== _attachSeq || !S.sceneId || S.busy) return;
    const j = (d.jobs || [])[0];
    if (!j) return;
    S.jobId = j.id;
    S.busy = true;
    genButtons();
    $('#prog').hidden = false;
    $('#progText').textContent = j.total
      ? `重新接上任务 ${j.done || 0}/${j.total}` : '重新接上任务…';
    $('#phase').textContent = j.phase || j.status || '';
    toast('已接上正在运行的任务');
    poll();
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && S.sceneId && !S.busy) attachRunningJob();
  });
  window.addEventListener('pageshow', () => {
    if (S.sceneId && !S.busy) attachRunningJob();
  });

  async function poll() {
    if (!S.jobId) return;
    let d;
    try {
      d = await api('/api/jobs/' + encodeURIComponent(S.jobId) + '?tail=120');
    } catch (e) {
      S.busy = false;
      S.jobId = null;
      genButtons();
      $('#phase').textContent = '轮询失败：' + (e.message || e);
      return;
    }
    renderJob(d);
    if (d.status === 'done' || d.status === 'failed' || d.status === 'cancelled') {
      finishJob(d);
      return;
    }
    S.timer = setTimeout(poll, 900);
  }

  async function finishJob(d) {
    clearTimeout(S.timer);
    S.busy = false;
    S.jobId = null;
    genButtons();
    if (d.status === 'done') {
      $('#progFill').style.width = '100%';
      $('#progText').textContent = '本次任务完成';
      toast('本次配音任务完成');
    } else if (d.status === 'cancelled') {
      $('#progText').textContent = '已取消';
      toast('任务已取消');
    } else {
      $('#progText').textContent = '生成失败';
      toast('生成失败：' + (d.error || '看日志'), 4200);
    }
    await reloadHead();
  }

  async function cancelGen() {
    if (!S.jobId) return;
    $('#cancelBtn').disabled = true;
    $('#phase').textContent = '正在取消…';
    try {
      await postJson('/api/jobs/' + encodeURIComponent(S.jobId) + '/cancel', {});
      toast('已发送取消请求');
    } catch (e) {
      $('#cancelBtn').disabled = !S.busy;
      toast('取消失败：' + (e.message || e));
    }
  }

  /* ---------------------------------------------------------- 启动 */
  function sceneFromHash() {
    const m = /^#\/gen\/(.+)$/.exec(location.hash || '');
    if (!m) return null;
    try { return decodeURIComponent(m[1]); } catch { return null; }
  }

  async function loadCatalog() {
    const setup = await api('/api/setup/status?light=1').catch(() => null);
    S.needModel = !setup || setup.dubReady === false || setup.items?.some(item => ['runtime', 'model', 'voices'].includes(item.key) && !item.ready);
    $('#dubSetup').hidden = !S.needModel;
    try {
      const cat = await api('/api/catalog', { cache: 'no-store' });
      buildTree(cat);
      $('#chapQ').disabled = !S.flat.length;
      $('#chapQ').value = history.state?.genFilter || '';
      renderList();
      const wanted = sceneFromHash() || localStorage.getItem('ts.gen.scene');
      if (wanted && S.flat.some(c => c.id === wanted)) {
        selectScene(wanted, { hash: !sceneFromHash() });
      } else if (!S.flat.length || sceneFromHash()) {
        const missing = sceneFromHash();
        const link = missing ? 'index.html#/read/' + encodeURIComponent(missing) : 'index.html';
        $('#empty').innerHTML = `<h2>${missing ? '这章还没有下载' : '先选一章故事'}</h2>
          <div>下载章节正文后，就能在这里选择角色音色、生成本地配音。</div>
          <a class="btn-fill" href="${esc(link)}">${missing ? '查看章节' : '去目录选章'}</a>`;
      } else {
        $('#empty').innerHTML = '<h2>选择要配音的章节</h2><div>从左侧选择已下载的章节，再为角色配置音色。</div>';
      }
    } catch (e) {
      $('#chapStat').textContent = '目录读取失败';
      const sc = await backendState();
      if (sc && sc.state === 'failed') { showBackendFail(sc); return; }
      $('#empty').innerHTML = `<div class="warn-box backend-fail"><b>读取目录失败</b>：${esc(e.message || e)}`
        + (IS_ELECTRON ? '<button id="retryBackend" class="btn-line" type="button">点此重试</button>' : '')
        + '</div>';
      const btn = $('#retryBackend');
      if (btn) btn.addEventListener('click', retryBackend);
    }
  }

  function bindEvents() {
    $('#chapQ').addEventListener('input', () => {
      window.tsNavigation.remember({ genFilter: $('#chapQ').value });
      renderList();
    });
    document.addEventListener('keydown', (e) => {
      const t = e.target;
      const typing = t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA');
      if (e.key === '/' && !typing) { e.preventDefault(); $('#chapQ').focus(); }
      if (e.key === 'Escape' && t === $('#chapQ')) { t.value = ''; t.dispatchEvent(new Event('input')); }
    });
    window.addEventListener('hashchange', () => {
      const id = sceneFromHash();
      if (id && id !== S.sceneId) selectScene(id, { hash: false });
    });
  }

  async function boot() {
    bindEvents();
    const ok = await gate();
    if (!ok) return;
    await loadCatalog();
  }

  // 验收/调试钩子（控制台里可直接驱动）
  window.__tsGen = {
    state: S,
    select: (id) => selectScene(id),
    generate: () => startGen(),
    cancel: () => cancelGen(),
    setVoice: (speaker, voice) => {
      S.mapping[speaker] = voice;
      const it = S.rows.find((x) => x.spec.speaker === speaker);
      if (it) it.picker.setValue(voice);
      updateDirty();
    },
    openVoice: (speaker) => {
      const it = S.rows.find((x) => x.spec.speaker === speaker);
      if (it) it.picker.open();
      return !!it;
    },
    reset: () => resetCast(),
    overrides: () => currentOverrides(),
    portrait: Portrait,
  };

  boot();
})();
