'use strict';
/* ============================================================
   泰拉故事 · TERRA STORY — 渲染层
   一个 app 里两种模式：
     · 文本模式  #/read/<sceneId>   五语对照 / 章节树 / 逐句配音 / 进度记忆
     · 演出模式  #/play/<sceneId>   1280×720 舞台，按演出 cue 渲染
   数据来源（三种运行方式，同一套 UI）：
     · Electron   preload 暴露的 ipc（首选，file:// 加载本文件）
     · npm run dev desktop/dev-server.js（浏览器全功能后备）
     · uvicorn app.py（最简后备：目录 + 文本，无演出数据）
   ============================================================ */
(function () {
  const LANGS = [
    { code: 'zh', label: '简体中文', short: '简' },
    { code: 'tw', label: '繁體中文', short: '繁' },
    { code: 'en', label: 'English', short: 'EN' },
    { code: 'ja', label: '日本語', short: '日' },
    { code: 'ko', label: '한국어', short: '韩' },
  ];
  const LANG_SHORT = Object.fromEntries(LANGS.map((l) => [l.code, l.short]));
  const CAT_ORDER = ['主线剧情', '活动剧情', '故事集', '干员密录', '干员档案', '干员模组'];
  const STAGE_W = 1280, STAGE_H = 720;
  // PRTS StoryPlayer 的槽位横坐标：Ua={l:440,m:640,r:840}
  // （早先按 320/960 摆，两边各多推 120px，人物站得过开）
  const POS_X = { l: 440, m: 640, r: 840 };
  const CDN = 'https://torappu.prts.wiki';

  function normSlot(s) {
    if (s == null) return null;
    const k = String(s).toLowerCase();
    if (k === 'left' || k === '1' || k === 'l') return 'l';
    if (k === 'right' || k === '2' || k === 'r') return 'r';
    if (k === 'center' || k === 'middle' || k === '3' || k === 'm') return 'm';
    return null;
  }

  /* ==========================================================
     0. 小工具
     ========================================================== */
  const $ = (sel, root) => (root || document).querySelector(sel);

  function h(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === 'class') node.className = v;
        else if (k === 'text') node.textContent = v;
        else if (k === 'html') node.innerHTML = v;
        else if (k === 'style' && typeof v === 'object') Object.assign(node.style, v);
        else if (k === 'dataset') Object.assign(node.dataset, v);
        else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
        else node.setAttribute(k, v === true ? '' : v);
      }
    }
    for (const kid of kids.flat(8)) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.appendChild(typeof kid === 'object' ? kid : document.createTextNode(String(kid)));
    }
    return node;
  }

  const fmt = (n) => (typeof n === 'number' ? n.toLocaleString('en-US') : n);
  const pad2 = (n) => String(n ?? 0).padStart(2, '0');
  const clamp = (n, a, b) => Math.max(a, Math.min(b, n));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const num = (v, d) => (Number.isFinite(Number(v)) ? Number(v) : d);

  /* ---------------------------------------------------------- 后端地址
     Electron 里后端由主进程自己拉起，preload 注入 base URL（后半段 http 模式
     才用得到）；浏览器直连 uvicorn / dev-server 时留空 = 同源 /api。 */
  function apiBase() {
    try {
      if (window.terrastory && typeof window.terrastory.apiBase === 'function') {
        const v = window.terrastory.apiBase();
        if (v) return String(v).replace(/\/+$/, '');
      }
      if (window.tsApiBase) return String(window.tsApiBase).replace(/\/+$/, '');
    } catch { /* 忽略 */ }
    return '';
  }
  const apiUrl = (p) => apiBase() + p;

  function relFromResource(res) {
    let p = String(res || '');
    const i = p.indexOf(':');
    if (i >= 0) p = p.slice(i + 1);
    return p.replace(/^assets\/dyn\//, 'assets/');
  }

  /* ==========================================================
     1. 数据接口
     ========================================================== */
  let api = null;

  function makeElectronApi(T) {
    return {
      mode: 'electron',
      caps: { media: true, assets: true, scene: true, sfx: true },
      boot: () => T.boot(),
      scene: (id) => T.scene(id),
      media: (id) => T.media(id),
      sfx: (id) => T.sfx(id),
      locator: () => T.locator(),
      progressAll: () => T.progressAll(),
      progressGet: (id) => T.progressGet(id),
      progressSet: (id, v) => T.progressSet(id, v),
      assetUrl: (rel) => T.assetUrl(rel),
      audioUrl: (sceneId, file) => T.audioUrl(sceneId, file),
    };
  }

  function makeHttpApi(opt) {
    const { boot, caps } = opt;
    return {
      mode: boot.mode || 'http',
      caps,
      async boot() { return boot; },
      async scene(id) {
        const r = await fetch(apiUrl(`/api/scene/${encodeURIComponent(id)}`), { cache: 'no-store' });
        if (!r.ok) return { ok: false, error: '章节正文读取失败' };
        const d = await r.json();
        return { ok: true, id, entry: d.entry || null, lines: d.lines || [], audio: d.audio || null };
      },
      async media(id) {
        if (!caps.media) return { ok: false, available: false, lines: [] };
        const r = await fetch(apiUrl(`/api/media/${encodeURIComponent(id)}`), { cache: 'no-store' });
        if (!r.ok) return { ok: false, available: false, lines: [] };
        return r.json();
      },
      async sfx(id) {
        if (!caps.sfx) return { ok: false, cues: [] };
        const r = await fetch(apiUrl(`/api/sfx/${encodeURIComponent(id)}`), { cache: 'no-store' });
        if (!r.ok) return { ok: false, cues: [] };
        return r.json();
      },
      async locator() {
        if (!caps.media) return { data: {} };
        const r = await fetch(apiUrl('/api/locator'), { cache: 'no-store' });
        if (!r.ok) return { data: {} };
        return r.json();
      },
      async progressAll() {
        try { return JSON.parse(localStorage.getItem('ts.progress') || '{"scenes":{}}'); }
        catch { return { scenes: {} }; }
      },
      async progressGet(id) {
        const all = await this.progressAll();
        return (all.scenes || {})[id] || null;
      },
      async progressSet(id, val) {
        const all = await this.progressAll();
        all.scenes = all.scenes || {};
        all.scenes[id] = { ...(val || {}), at: Date.now() };
        try { localStorage.setItem('ts.progress', JSON.stringify(all)); } catch { /* 满 */ }
        return true;
      },
      assetUrl: (rel) => (caps.assets ? apiUrl(`/asset/${rel}`) : `${CDN}/${rel}`),
      audioUrl: (sceneId, file) => apiUrl(`/api/audio/${encodeURIComponent(sceneId)}/${encodeURIComponent(file)}`),
    };
  }

  function flattenLibraryCatalog(cat) {
    const entries = [];
    for (const c of cat.categories || []) {
      for (const g of c.groups || []) {
        for (const ch of g.chapters || []) {
          entries.push({
            id: ch.id,
            title: ch.title,
            chapter: g.title,
            category: c.title,
            groupId: g.id,
            tag: ch.tag || '',
            seq: ch.seq || 0,
            total: ch.total || 1,
            langs: ch.langs || ['zh'],
            // /api/boot 有真实值；退化到 /api/catalog 时旧数据可能没有这两个字段，
            // 那就保持 null（「未知」），不要伪造成 false。
            hasMedia: ch.hasMedia === undefined ? null : !!ch.hasMedia,
            hasScene: true,
            hasAudio: ch.hasAudio === undefined ? null : !!ch.hasAudio,
          });
        }
      }
    }
    return entries;
  }

  async function detectApi() {
    if (window.terrastory && window.terrastory.mode === 'electron') {
      return makeElectronApi(window.terrastory);
    }
    // desktop/dev-server.js
    try {
      const r = await fetch(apiUrl('/api/boot'), { cache: 'no-store' });
      if (r.ok) {
        const boot = await r.json();
        if (boot && Array.isArray(boot.catalog)) {
          return makeHttpApi({ boot, caps: { media: !!boot.media, assets: !!boot.assets, scene: true, sfx: !!boot.sfx } });
        }
      }
    } catch { /* 继续退化 */ }
    // 纯 uvicorn（app.py）
    const cat = await fetch(apiUrl('/api/catalog'), { cache: 'no-store' }).then((r) => {
      if (!r.ok) throw new Error('后端不可用');
      return r.json();
    });
    let health = null;
    try { health = await fetch(apiUrl('/api/health')).then((r) => r.json()); } catch { /* 可选 */ }
    return makeHttpApi({
      boot: {
        mode: 'uvicorn',
        stats: {
          chapters: cat.chapter_count || flattenLibraryCatalog(cat).length,
          scenes: health ? health.scenes : null,
          media: health ? health.media : null,
          dubbed: health ? health.audioChapters : null,
          assets: 0,
        },
        catalog: flattenLibraryCatalog(cat),
        progress: { scenes: {} },
      },
      caps: { media: false, assets: false, scene: true, sfx: false },
    });
  }

  /* ==========================================================
     2. 全局状态
     ========================================================== */
  const S = {
    api: null,
    mode: 'boot',
    stats: {},
    entries: [],
    byId: new Map(),
    tree: [],
    progress: { scenes: {} },
    lang: 'zh',
    compare: null,
    rate: 1,
    view: 'boot',
    viewReady: null,
    reader: null,
    rail: null,
    player: null,
    audio: null,
    locator: null,
    locatorPromise: null,
  };

  const viewEl = $('#view');
  const navEl = $('#nav');
  const sheetEl = $('#sheet');
  const toastEl = $('#toast');
  const bootSub = $('#bootSub');

  let toastTimer = null;
  function toast(msg) {
    toastEl.textContent = msg;
    toastEl.hidden = false;
    requestAnimationFrame(() => toastEl.classList.add('show'));
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.classList.remove('show');
      setTimeout(() => { toastEl.hidden = true; }, 400);
    }, 2400);
  }

  /* ==========================================================
     3. 目录树
     ========================================================== */
  function buildTree(entries) {
    const buckets = new Map();
    for (const e of entries) {
      const cat = e.category || '其他';
      if (!buckets.has(cat)) buckets.set(cat, new Map());
      const groups = buckets.get(cat);
      const gid = e.groupId || e.id;
      if (!groups.has(gid)) groups.set(gid, []);
      groups.get(gid).push(e);
    }
    const ordered = CAT_ORDER.filter((c) => buckets.has(c))
      .concat([...buckets.keys()].filter((c) => !CAT_ORDER.includes(c)));
    const out = [];
    for (const cat of ordered) {
      const groups = [];
      let count = 0;
      for (const [gid, list] of buckets.get(cat)) {
        list.sort((a, b) => (a.seq || 0) - (b.seq || 0));
        count += list.length;
        groups.push({ id: gid, title: list[0].chapter || list[0].title, chapters: list });
      }
      groups.sort((a, b) => (a.chapters[0].seq || 0) - (b.chapters[0].seq || 0));
      out.push({ key: cat, title: cat, groups, count });
    }
    return out;
  }

  /* ==========================================================
     4. 启动
     ========================================================== */
  async function boot() {
    try {
      api = await detectApi();
      S.api = api;
      S.mode = api.mode;
      const b = await api.boot();
      S.stats = b.stats || {};
      S.entries = b.catalog || [];
      S.progress = b.progress || { scenes: {} };
      S.tree = buildTree(S.entries);
      for (const e of S.entries) S.byId.set(e.id, e);
      $('#navStat').textContent = S.mode === 'electron' ? 'LOCAL · ELECTRON' : S.mode === 'uvicorn' ? 'HTTP · UVICORN' : 'HTTP · DEV SERVER';
      navEl.setAttribute('aria-hidden', 'false');
      document.body.classList.remove('view-boot');
      await route();
      restoreStageScroll();
      window.addEventListener('hashchange', () => { route(); });
      window.addEventListener('scroll', onScroll, { passive: true });
    } catch (e) {
      const msg = String((e && e.message) || e);
      // 素材还没下载是最常见的原因（catalog.json 不存在），不该给用户看 ENOENT 原文
      const missing = /ENOENT|no such file|404|未镜像|catalog\.json/i.test(msg);
      bootSub.innerHTML = '';
      if (missing) {
        const wrap = document.createElement('div');
        wrap.className = 'boot-empty';
        wrap.innerHTML =
          '<div class="boot-empty-t">素材还没有准备好</div>'
          + '<div class="boot-empty-d">首次使用需要先下载剧情与美术资源（约 11 GB）。'
          + '在桌面版里双击 <b>TerraStory.exe</b> 会提示开始下载；'
          + '源码运行时执行 <code>python pipeline/bootstrap.py</code>。</div>'
          + '<div class="boot-empty-r">下载完成后刷新本页即可。</div>';
        bootSub.appendChild(wrap);
      } else {
        bootSub.textContent = '载入失败：' + msg;
      }
      console.error(e);
    }
  }

  /* 从演出返回时把滚动位置恢复回去（只恢复一次，且仅当目标 URL 一致） */
  function restoreStageScroll() {
    let rec = null;
    try { rec = JSON.parse(sessionStorage.getItem('ts.stageBack') || 'null'); } catch { /* ignore */ }
    if (!rec || !rec.url) return;
    try { sessionStorage.removeItem('ts.stageBack'); } catch { /* ignore */ }
    const here = `${location.origin}${location.pathname}${location.search}${location.hash || '#/'}`;
    if (rec.url !== here) return;
    if (Date.now() - (rec.at || 0) > 10 * 60 * 1000) return;   // 十分钟内才恢复
    // 等路由渲染完再滚
    requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, rec.y || 0)));
  }

  let scrolled = false;
  function onScroll() {
    const stuck = window.scrollY > 24;
    if (stuck !== scrolled) { scrolled = stuck; navEl.classList.toggle('is-stuck', stuck); }
    const mini = document.querySelector('.mini');
    if (mini) mini.classList.toggle('is-on', window.scrollY > window.innerHeight * 0.62);
  }

  /* ==========================================================
     5. 路由
     ========================================================== */
  function go(hash) { location.hash = hash; }

  function cleanup() {
    if (S.audio) { try { S.audio.pause(); } catch { /* noop */ } }
    if (S.reader && S.reader.destroy) S.reader.destroy();
    if (S.player && S.player.destroy) S.player.destroy();
    destroyRail();
    S.reader = null;
    S.player = null;
    sheetClose();
    window.scrollTo(0, 0);
  }

  async function route() {
    cleanup();
    const raw = (location.hash || '').replace(/^#/, '');
    const [pathPart, queryPart] = raw.split('?');
    const parts = pathPart.split('/').filter(Boolean);       // ['read', id]
    const view = parts[0] || 'catalog';
    const id = parts[1] || null;
    // 页面内锚点（#cat-3 之类）不是路由。如果 hash 里混进了这种值
    // （旧链接、外部跳转、或某处代码写了 location.hash），不能当成未知视图
    // 回落到「重建目录 + 滚回顶部」，那样看起来就是"点一下就弹回首页"。
    // 正确做法：清掉锚点、正常渲染目录、然后滚到对应分类。
    const anchorHit = /^cat-(\d+)$/.exec(view);
    if (anchorHit) {
      try {
        history.replaceState(null, '', location.pathname + location.search);
      } catch { /* file:// 下可能不允许，忽略 */ }
      S.view = 'catalog';
      const p = viewCatalog();
      const sec = document.getElementById('cat-' + anchorHit[1]);
      if (sec) requestAnimationFrame(() => sec.scrollIntoView({ block: 'start' }));
      return p;
    }
    const q = new URLSearchParams(queryPart || '');
    setNav(view);
    const isStage = view === 'stage' || (view === 'play' && !!id);
    document.body.classList.toggle('view-catalog', view === 'catalog');
    document.body.classList.toggle('view-read', view === 'read');
    // 演出列表页是可以滚动的普通页面，#/play/<id> 才是整屏舞台
    document.body.classList.toggle('view-play', isStage);
    document.body.classList.toggle('view-playlist', view === 'play' && !id);
    S.view = view;
    S.viewReady = null;

    if (view === 'read') {
      const target = id || recentChapter();
      if (!target) return go('#/');
      S.viewReady = viewReader(target, {
        compare: q.has('dual') ? (q.get('dual') || null) : undefined,
        lang: q.get('lang') || undefined,
        line: q.has('line') ? Number(q.get('line')) : undefined,
      });
      return S.viewReady;
    }
    if (view === 'play' && !id) {
      // 导航「演出」→ 可回放章节列表（以前这里直接 go('#/')，看起来就是点了没反应）
      S.viewReady = viewPlayList();
      return S.viewReady;
    }
    if (view === 'play' || view === 'stage') {
      if (!id) return go('#/');
      S.viewReady = viewPlay(id, q.has('cue') ? (Number(q.get('cue')) || 0) : undefined);
      // ?autotest=<秒>：无人值守连播采样，控制台里能直接看推进/配音状态
      if (q.has('autotest')) {
        const secs = Number(q.get('autotest')) || 60;
        setTimeout(() => {
          window.__tsAutotest({ id, seconds: secs })
            .then((r) => console.log('[autotest] DONE', JSON.stringify(r)))
            .catch((e) => console.log('[autotest] FAIL', e && e.message));
        }, 400);
      }
      return S.viewReady;
    }
    if (view === 'gen' || view === 'search') {
      // 生成 / 搜索是独立页面（web/gen.html、web/search.html），各带导航；
      // 这里只负责把 #/gen、#/search 跳过去，保留 hash 便于深链。
      const page = location.pathname.replace(/[^/]*$/, view + '.html');
      location.replace(page + (location.hash || ''));
      return null;
    }
    S.viewReady = viewCatalog();
    return S.viewReady;
  }

  function setNav(view) {
    for (const a of navEl.querySelectorAll('.nav-links a')) {
      const k = a.dataset.nav;
      a.classList.toggle('is-active',
        (k === 'catalog' && (view === 'catalog')) ||
        (k === 'read' && view === 'read') ||
        (k === 'play' && (view === 'play' || view === 'stage')) ||
        (k === 'gen' && view === 'gen') ||
        (k === 'search' && view === 'search'));
    }
  }

  function recentChapter() {
    let best = null;
    for (const [id, p] of Object.entries(S.progress.scenes || {})) {
      if (!best || (p.at || 0) > (best.p.at || 0)) best = { id, p };
    }
    return best ? best.id : (S.entries[0] && S.entries[0].id);
  }

  /* ==========================================================
     5a. 滚动滑轨（web/scrollrail.js）
     ----------------------------------------------------------
     目录 / 文本 / 演出列表滚的都是 window（原生滚动条在窗口右缘），
     统一把 rail 浮在窗口右缘：上避 74px 导航，下避播放条。
     结构单元由各页面自己的 marks() 提供，rail 只在 refresh() 时取一次，
     滚动帧内不再查询 DOM。
     ========================================================== */
  function destroyRail() {
    if (!S.rail) return;
    try { S.rail.destroy(); } catch { /* noop */ }
    S.rail = null;
  }

  /** 元素在内容坐标系里的 y（window 滚动） */
  function docTop(el) {
    return el.getBoundingClientRect().top + (window.scrollY || document.documentElement.scrollTop || 0);
  }

  function attachPageRail(opts) {
    destroyRail();
    if (typeof window.attachRail !== 'function') return null;
    const navH = navEl ? (navEl.offsetHeight || 74) : 74;
    S.rail = window.attachRail(document.scrollingElement || document.documentElement, {
      name: opts.name,
      ariaLabel: opts.ariaLabel || '滚动滑轨',
      top: navH,
      bottom: opts.bottom || 0,
      marks: opts.marks,
      format: (i, total) => `${i + 1} / ${total}`,
      onJump: opts.onJump,
    });
    if (S.rail) {
      /* 字体/图片落位后高度会变，补两次 refresh（同步下一帧 + 字体就绪） */
      const again = () => { if (S.rail) S.rail.refresh(); };
      requestAnimationFrame(again);
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(again).catch(() => { /* noop */ });
      window.__tsRail = S.rail;
    }
    return S.rail;
  }

  function clipText(s, n) {
    s = String(s || '');
    return s.length > n ? s.slice(0, n) + '…' : s;
  }

  /** 目录页结构单元：每个活动分组（.group）一条，标签「分类 · 活动」 */
  function catalogRailMarks() {
    const out = [];
    let index = 0;
    for (const sec of viewEl.querySelectorAll('.cat')) {
      if (!sec.offsetHeight) continue;
      const catEl = sec.querySelector('.cat-title');
      const cat = catEl ? catEl.textContent.trim() : '';
      for (const grp of sec.querySelectorAll('.group')) {
        if (!grp.offsetHeight) continue;
        const nm = grp.querySelector('.group-name');
        const name = nm
          ? (nm.firstChild && nm.firstChild.nodeType === 3 ? nm.firstChild.textContent : nm.textContent).trim()
          : '';
        out.push({
          label: clipText(name || `分组 ${index + 1}`, 30),
          group: cat,
          index: index++,
          y: docTop(grp),
        });
      }
    }
    return out;
  }

  /** 演出列表页结构单元：每个活动分组（.pl-group）一条 */
  function playlistRailMarks() {
    const out = [];
    let index = 0;
    for (const sec of viewEl.querySelectorAll('.cat')) {
      if (!sec.offsetHeight) continue;
      const catEl = sec.querySelector('.cat-title');
      const cat = catEl ? catEl.textContent.trim() : '';
      for (const grp of sec.querySelectorAll('.pl-group')) {
        if (!grp.offsetHeight) continue;
        const nm = grp.querySelector('.pl-group-name');
        out.push({
          label: clipText(nm ? nm.textContent.trim() : `分组 ${index + 1}`, 30),
          group: cat,
          index: index++,
          y: docTop(grp),
        });
      }
    }
    return out;
  }

  /* ==========================================================
     6. 目录页
     ========================================================== */
  function statNumber(v) {
    return v === null || v === undefined ? '—' : fmt(v);
  }

  async function viewCatalog() {
    viewEl.innerHTML = '';
    const hero = h('section', { class: 'hero' },
      h('div', { class: 'hero-inner' },
        h('div', { class: 'hero-eyebrow' }, 'Arknights · Offline Story Archive'),
        h('h1', { class: 'hero-title' }, '泰拉故事'),
        h('div', { class: 'hero-rule' }),
        h('p', { class: 'hero-lede' },
          '《明日方舟》剧情离线档案。',
          h('em', {}, '三千余章'), '正文与演出数据落盘于本机，',
          '五语对照阅读、逐句播放本地合成的配音，',
          '或让画面按原始演出脚本重新走一遍。'),
        h('div', { class: 'hero-stats' },
          statCell(S.stats.chapters, '章节条目'),
          statCell(S.stats.scenes, '章节正文'),
          statCell(S.stats.media, '演出数据'),
          statCell(S.stats.dubbed, '已配章节')),
        h('div', { class: 'search-row' },
          h('span', { class: 'slabel' }, '检索'),
          h('input', {
            id: 'q', type: 'search', placeholder: '标题 / 章节 / 标签 / 干员名…', autocomplete: 'off',
            oninput: (e) => filterCatalog(e.target.value.trim()),
          }),
          h('span', { class: 'scount', id: 'scount' }, '')),
      ),
      h('div', { class: 'hero-scroll', 'aria-hidden': 'true' }, h('i'), 'SCROLL'));

    viewEl.appendChild(hero);

    // 左侧分类索引
    const mini = h('nav', { class: 'mini', 'aria-hidden': 'true' });
    S.tree.forEach((cat, i) => {
      // 注意：这里不能让它改 location.hash —— hash 是路由，'#cat-3' 会被
      // route() 当成未知视图，回落到 viewCatalog() 并 scrollTo(0,0)，
      // 表现就是「点侧边导航弹回首页」。改成原地平滑滚动。
      mini.appendChild(h('a', {
        href: '#cat-' + i,
        dataset: { target: 'cat-' + i },
        onclick: (ev) => {
          ev.preventDefault();
          const sec = document.getElementById('cat-' + i);
          if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
        },
      },
      h('b', {}, pad2(i + 1)), h('span', {}, cat.title)));
    });
    viewEl.appendChild(mini);

    // 分类段落
    S.tree.forEach((cat, i) => {
      const head = h('header', { class: 'cat-head' },
        h('span', { class: 'cat-no' }, pad2(i + 1)),
        h('h2', { class: 'cat-title' }, cat.title),
        h('span', { class: 'cat-count' }, `${fmt(cat.count)} 章`));
      const groups = h('div', { class: 'groups' });
      for (const g of cat.groups) {
        const counts = new Map();
        for (const e of g.chapters) counts.set(e.title, (counts.get(e.title) || 0) + 1);
        const chaps = h('div', { class: 'chaps' });
        for (const e of g.chapters) chaps.appendChild(chapChip(e, counts.get(e.title) > 1));
        groups.appendChild(h('div', { class: 'group', dataset: { gid: g.id } },
          h('div', { class: 'group-name' }, g.title,
            h('small', {}, `${g.chapters.length} 章`)),
          chaps));
      }
      viewEl.appendChild(h('section', { class: 'cat', id: 'cat-' + i },
        h('div', { class: 'cat-inner' }, head, groups)));
    });

    if (!S.tree.length) {
      viewEl.appendChild(h('section', { class: 'cat' },
        h('div', { class: 'cat-inner' },
          h('div', { class: 'cat-empty' }, '目录为空：data/library/catalog.json 还没生成。'))));
    }

    // 分类索引跟随
    if (window.IntersectionObserver) {
      const io = new IntersectionObserver((ents) => {
        for (const en of ents) {
          if (!en.isIntersecting) continue;
          const i = Number(en.target.id.replace('cat-', ''));
          for (const a of document.querySelectorAll('.mini a')) {
            a.classList.toggle('is-cur', a.dataset.target === 'cat-' + i);
          }
        }
      }, { rootMargin: '-45% 0px -50% 0px' });
      for (const sec of viewEl.querySelectorAll('.cat')) io.observe(sec);
    }
    $('#scount').textContent = `${fmt(S.entries.length)} 条`;
    attachPageRail({ name: 'catalog', ariaLabel: '目录结构滑轨', marks: catalogRailMarks });
    onScroll();
    return 'catalog';
  }

  function statCell(v, label) {
    return h('div', { class: 'hero-stat' },
      h('b', {}, statNumber(v)),
      h('span', {}, label));
  }

  function tagSuffix(tag) {
    const t = tag || '';
    if (t.includes('行动前')) return '前';
    if (t.includes('行动后')) return '后';
    if (t.includes('幕间')) return '间';
    return '';
  }

  function chapCode(e) {
    const t = (e.tag || '').split('·')[0].trim();
    if (t && t.length <= 6 && !/^(幕间|干员档案|干员模组|第\d节)$/.test(t)) return t;
    return pad2(e.seq);
  }

  function chapChip(e, dup) {
    const badges = h('span', { class: 'chap-badges' });
    if (e.hasMedia) badges.appendChild(h('i', { class: 'b-media', title: '有演出数据' }, '◈'));
    if (e.hasAudio) badges.appendChild(h('i', { class: 'b-audio', title: '有已生成配音' }, '♪'));
    const tag = e.tag || '';
    const suffix = dup ? tagSuffix(tag) : '';
    return h('button', {
      class: 'chap',
      dataset: { id: e.id },
      title: tag,
      onclick: () => openSheet(e),
    },
      h('span', { class: 'chap-no' }, chapCode(e)),
      h('span', { class: 'chap-title' }, e.title),
      suffix ? h('em', { class: 'chap-suf' }, suffix) : null,
      badges);
  }

  function filterCatalog(q) {
    const needle = q.toLowerCase();
    let shown = 0;
    for (const sec of viewEl.querySelectorAll('.cat')) {
      let secShown = 0;
      for (const grp of sec.querySelectorAll('.group')) {
        const gname = $('.group-name', grp).textContent.toLowerCase();
        let grpShown = 0;
        for (const chip of grp.querySelectorAll('.chap')) {
          const e = S.byId.get(chip.dataset.id) || {};
          const hay = `${e.title || ''} ${e.chapter || ''} ${e.category || ''} ${e.tag || ''} ${e.id}`.toLowerCase();
          const hit = !needle || hay.includes(needle) || gname.includes(needle);
          chip.style.display = hit ? '' : 'none';
          if (hit) grpShown++;
        }
        grp.style.display = grpShown ? '' : 'none';
        secShown += grpShown;
      }
      sec.style.display = secShown || !needle ? '' : 'none';
      shown += secShown;
    }
    const sc = $('#scount');
    if (sc) sc.textContent = needle ? `${fmt(shown)} 条匹配` : `${fmt(S.entries.length)} 条`;
    /* 过滤会隐藏整组，刻度要跟着重排（marks() 已跳过零高度分组） */
    if (S.rail) S.rail.refresh();
  }

  /* ==========================================================
     6a. 演出章节列表（顶部导航「演出」= #/play）
     ----------------------------------------------------------
     只列「本地有演出数据」的章节（boot 里的 hasMedia = data/library/media/<id>.*.json），
     按 分类 → 活动 分组；点一行直接进 PRTS 演出宿主页（openStage）。
     以前 #/play 没有 id 时直接 go('#/')，所以点「演出」看起来什么都没发生。
     ========================================================== */
  function playRow(e) {
    const dub = e.hasAudio === true;
    return h('button', {
      class: 'pl-row',
      dataset: { playId: e.id },
      title: `${e.category} · ${e.chapter} / ${e.title}${e.tag ? ' · ' + e.tag : ''}`,
      onclick: () => openStage(e.id),
    },
      h('span', { class: 'pl-code' }, chapCode(e)),
      h('span', { class: 'pl-body' },
        h('span', { class: 'pl-name' }, e.title),
        h('span', { class: 'pl-sub' }, e.tag || e.category)),
      h('span', { class: 'pl-right' },
        h('i', {
          class: 'pl-badge ' + (dub ? 'is-dub' : 'is-nodub'),
          title: dub ? '本机已生成逐句配音' : '还没有配音（演出只放音效 / BGM）',
        }, dub ? '已配音' : '未配音'),
        h('span', { class: 'pl-enter' }, '进入演出', h('em', {}, '›'))));
  }

  function filterPlayList(q) {
    const needle = q.toLowerCase();
    let shown = 0;
    for (const sec of viewEl.querySelectorAll('.cat')) {
      let secShown = 0;
      for (const grp of sec.querySelectorAll('.pl-group')) {
        let grpShown = 0;
        for (const row of grp.querySelectorAll('.pl-row')) {
          const e = S.byId.get(row.dataset.playId) || {};
          const hay = `${e.title || ''} ${e.chapter || ''} ${e.category || ''} ${e.tag || ''} ${e.id}`.toLowerCase();
          const hit = !needle || hay.includes(needle);
          row.style.display = hit ? '' : 'none';
          if (hit) grpShown++;
        }
        grp.style.display = grpShown ? '' : 'none';
        secShown += grpShown;
      }
      sec.style.display = secShown || !needle ? '' : 'none';
      shown += secShown;
    }
    const el = $('#plcount');
    if (el) el.textContent = needle ? `${fmt(shown)} 章匹配` : `${fmt(shown)} 章`;
    if (S.rail) S.rail.refresh();
  }

  async function viewPlayList() {
    viewEl.innerHTML = '';
    const caps = (S.api && S.api.caps) || {};
    const media = S.entries.filter((e) => e.hasMedia === true);
    const dubbed = media.filter((e) => e.hasAudio === true).length;
    const tree = buildTree(media);

    viewEl.appendChild(h('section', { class: 'hero pl-hero' },
      h('div', { class: 'hero-inner' },
        h('div', { class: 'hero-eyebrow' }, 'ScenarioSimulator · 演出回放'),
        h('h1', { class: 'hero-title' }, '演出'),
        h('div', { class: 'hero-rule' }),
        h('p', { class: 'hero-lede' },
          '按 PRTS 原始演出脚本重走一遍：立绘、背景、CG、音效，以及本机合成的逐句配音。',
          h('em', {}, fmt(media.length) + ' 章'), '已镜像演出数据，点击任意一行直接进入。'),
        h('div', { class: 'hero-stats' },
          statCell(media.length, '可回放章节'),
          statCell(dubbed, '已配音'),
          statCell(tree.length, '分类'),
          statCell(media.length ? (dubbed / media.length * 100).toFixed(1) + '%' : '—', '配音覆盖')),
        h('div', { class: 'search-row' },
          h('span', { class: 'slabel' }, '检索'),
          h('input', {
            id: 'plq', type: 'search', autocomplete: 'off',
            placeholder: '活动 / 章节 / 标签 / sceneId…',
            oninput: (ev) => filterPlayList(ev.target.value.trim()),
          }),
          h('span', { class: 'scount', id: 'plcount' }, `${fmt(media.length)} 章`)))));

    if (!media.length) {
      viewEl.appendChild(h('section', { class: 'cat' },
        h('div', { class: 'cat-inner' },
          h('div', { class: 'cat-empty' },
            caps.media === false
              ? '当前运行方式没有演出数据接口：用 `cd desktop && npm start` 打开桌面版。'
              : '还没有镜像演出数据（data/library/media 为空）：先跑 pipeline/fetch_assets.py。'))));
      document.title = '演出 · 泰拉故事';
      onScroll();
      return 'play';
    }

    // 左侧分类索引（和目录页同一套 .mini）
    const mini = h('nav', { class: 'mini', 'aria-hidden': 'true' });
    tree.forEach((cat, i) => mini.appendChild(h('a', {
      href: '#plcat-' + i,
      dataset: { target: 'plcat-' + i },
      onclick: (ev) => {
        ev.preventDefault();
        const sec = document.getElementById('plcat-' + i);
        if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
      },
    }, h('b', {}, pad2(i + 1)), h('span', {}, cat.title))));
    viewEl.appendChild(mini);

    tree.forEach((cat, i) => {
      const inner = h('div', { class: 'cat-inner' },
        h('header', { class: 'cat-head' },
          h('span', { class: 'cat-no' }, pad2(i + 1)),
          h('h2', { class: 'cat-title' }, cat.title),
          h('span', { class: 'cat-count' }, `${fmt(cat.count)} 章可演出`)));
      const groups = h('div', { class: 'pl-groups' });
      for (const g of cat.groups) {
        const dub = g.chapters.filter((c) => c.hasAudio === true).length;
        const rows = h('div', { class: 'pl-rows' });
        for (const e of g.chapters) rows.appendChild(playRow(e));
        groups.appendChild(h('div', { class: 'pl-group' },
          h('div', { class: 'pl-group-head' },
            h('span', { class: 'pl-group-name' }, g.title),
            h('span', { class: 'pl-group-meta' },
              `${g.chapters.length} 章 · `, dub ? `${dub} 章已配音` : '未配音')),
          rows));
      }
      inner.appendChild(groups);
      viewEl.appendChild(h('section', { class: 'cat', id: 'plcat-' + i }, inner));
    });

    if (window.IntersectionObserver) {
      const io = new IntersectionObserver((ents) => {
        for (const en of ents) {
          if (!en.isIntersecting) continue;
          const i = Number(en.target.id.replace('plcat-', ''));
          for (const a of document.querySelectorAll('.mini a')) {
            a.classList.toggle('is-cur', a.dataset.target === 'plcat-' + i);
          }
        }
      }, { rootMargin: '-45% 0px -50% 0px' });
      for (const sec of viewEl.querySelectorAll('.cat')) io.observe(sec);
    }

    document.title = '演出 · 泰拉故事';
    attachPageRail({ name: 'playlist', ariaLabel: '演出章节滑轨', marks: playlistRailMarks });
    onScroll();
    return 'play';
  }

  /* ==========================================================
     6b. 演出入口 —— PRTS ScenarioSimulator 宿主页
     ----------------------------------------------------------
     Electron 走 tstory://web/sim/host.html（主进程协议映射到 web/sim 与 data/）；
     dev-server 走同目录的 /sim/host.html。
     经典渲染（我们自己的 StagePlayer）留在 #/play/<id>，作为后备入口。
     ========================================================== */
  function simHostUrl(sceneId, opt) {
    const q = new URLSearchParams();
    q.set('scene', sceneId);
    // 返回目标 = 进入演出前所在的界面（保留 hash，比如 #/play 列表或 #/read/<id>），
    // 不再一律回目录首页——剧情有 2000+ 章，回去等于让用户重新翻。
    const back = `${location.origin}${location.pathname}${location.search}${location.hash || '#/'}`;
    q.set('back', back);
    // 顺手记住滚动位置，回来时恢复（长列表尤其重要）
    try {
      sessionStorage.setItem('ts.stageBack', JSON.stringify({
        url: back, y: window.scrollY || 0, at: Date.now(),
      }));
    } catch { /* 隐私模式忽略 */ }
    if (opt && opt.drive) q.set('drive', String(opt.drive));
    if (opt && opt.hud !== undefined) q.set('hud', String(opt.hud));
    if (opt && opt.hq !== undefined) q.set('hq', String(opt.hq));
    if (opt && opt.shake !== undefined) q.set('shake', String(opt.shake));
    if (opt && opt.dwell) q.set('dwell', String(opt.dwell));
    const base = S.api && S.api.mode === 'electron'
      ? 'tstory://web/sim/host.html'
      : 'sim/host.html';
    return `${base}?${q.toString()}`;
  }

  function openStage(sceneId, opt) {
    if (!sceneId) return null;
    const url = simHostUrl(sceneId, opt);
    // 两套引擎二选一：默认 PRTS 官方引擎；?engine=classic 或 hash 路由走后备
    if (opt && opt.engine === 'classic') {
      go('#/play/' + encodeURIComponent(sceneId));
      return url;
    }
    // Electron：整页跳转交给主进程（渲染层直接改 location 到 tstory:// 会被拦）
    const T = window.terrastory;
    if (T && typeof T.nav === 'function') T.nav(url).catch(() => { location.href = url; });
    else location.href = url;
    return url;
  }
  window.__tsOpenStage = openStage;
  window.__tsSimHostUrl = simHostUrl;

  /* ==========================================================
     7. 章节抽屉
     ========================================================== */
  function openSheet(e) {
    const panel = $('.sheet-panel', sheetEl);
    panel.innerHTML = '';
    const langs = (e.langs || ['zh']).map((lg) => h('i', {}, LANG_SHORT[lg] || lg));
    const hasMedia = e.hasMedia === null ? null : !!e.hasMedia;
    const canPlay = S.api.caps.media && hasMedia !== false;

    panel.append(
      h('button', { class: 'sheet-close', onclick: sheetClose, 'aria-label': '关闭' }, '✕'),
      h('div', { class: 'sheet-eyebrow' }, `${e.category} · ${e.chapter}`),
      h('h2', { class: 'sheet-title' }, e.title),
      h('div', { class: 'sheet-chapter' }, e.tag || ''),
      h('div', { class: 'sheet-rule' }),
      h('dl', { class: 'sheet-meta' },
        h('dt', {}, '编号'), h('dd', {}, pad2(e.seq) + (e.total ? ` / ${pad2(e.total)}` : '')),
        h('dt', {}, '语言'), h('dd', {}, h('span', { class: 'lang' }, ...langs)),
        h('dt', {}, '演出数据'), h('dd', {}, hasMedia === null
          ? h('span', { class: 'no' }, '未知')
          : hasMedia ? h('span', { class: 'yes' }, '已镜像') : h('span', { class: 'no' }, '未镜像')),
        h('dt', {}, '本地配音'), h('dd', {}, e.hasAudio
          ? h('span', { class: 'yes' }, '已生成')
          : h('span', { class: 'no' }, '未生成')),
        h('dt', {}, '章节 ID'), h('dd', { style: { fontSize: '10px', letterSpacing: '.04em', color: 'rgba(233,231,226,.34)' } }, e.id),
      ),
      h('div', { class: 'sheet-actions' },
        h('button', { class: 'btn-fill', onclick: () => { sheetClose(); go('#/read/' + encodeURIComponent(e.id)); } }, '阅读文本'),
        h('button', {
          class: 'btn-line',
          disabled: !canPlay,
          title: canPlay ? '' : (S.api.caps.media ? '这一章没有演出数据' : '当前运行方式没有演出数据（请用 Electron 或 npm run dev）'),
          onclick: () => { if (canPlay) { sheetClose(); openStage(e.id); } },
        }, '观看演出'),
      ),
      h('div', { class: 'sheet-foot' },
        h('span', {}, '演出引擎：PRTS ScenarioSimulator（本地化）')),
      h('div', { class: 'sheet-id' }, e.id),
    );
    sheetEl.hidden = false;
    document.body.classList.add('sheet-open');
    document.addEventListener('keydown', sheetEsc);
  }

  function sheetEsc(e) { if (e.key === 'Escape') sheetClose(); }

  function sheetClose() {
    if (sheetEl.hidden) return;
    sheetEl.hidden = true;
    document.body.classList.remove('sheet-open');
    document.removeEventListener('keydown', sheetEsc);
  }

  sheetEl.addEventListener('click', (e) => {
    if (e.target.dataset && e.target.dataset.close) sheetClose();
  });

  /* ==========================================================
     8. 文本模式
     ========================================================== */
  /* 剧本里的换行是**字面量反斜杠 n**（'\\n我犹豫了很久…'），不是真换行。
     直接塞进 DOM 会原样显示成 "\n"。这里统一转成真实换行符；
     顺带把 \\r、\\t 和全角空格外的多余空格收拾掉。 */
  function unescapeText(s) {
    if (!s) return '';
    return String(s)
      .replace(/\\r\\n|\\n|\\r/g, '\n')
      .replace(/\\t/g, '  ')
      .replace(/\u200b/g, '')
      .replace(/^\n+/, '')
      .replace(/\n+$/, '');
  }

  /** 去标签/压空白：给滑轨气泡用的单行摘要（正文里 screen 文本常带 <i>） */
  function cleanInline(s) {
    return String(s || '')
      .replace(/<[^>]*>/g, '')
      .replace(/&nbsp;/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  /* Unity 富文本标签：剧本原文（data/library/scene/*.json 的 lines）里带
     <color=#…>…</color>、<i>、<b>、<p=1>…</>，是给游戏内 Text 组件的。
     展示层必须自己清一次 —— 三条数据链路里只有一条在后端清过：
       · Electron    preload ts:scene      → desktop/main.js 直接回原始 scene.lines
       · npm run dev GET /api/scene        → desktop/dev-server.js 同样回原始 lines
       · uvicorn     GET /api/scene        → app.py 走 library.playback_lines()，后端已清
     所以这里是唯一对三种运行方式都生效的一层。
     <p=N> 是**分段**不是无用标签：换成换行（.line-text 是 white-space: pre-line），
     直接删会把「…六号实验室」和「1102年1月18日」粘成一句。
     只白名单清游戏自己的标签，别误伤 <PRTS's First Functional Test> 这类正文。 */
  const RICH_TAG = /<\/?(?:color|b|i|u|s|size|p|link|material|alpha|quad|sprite)\b[^<>]*>/gi;
  function stripRich(s) {
    if (!s || s.indexOf('<') < 0) return s || '';
    return String(s)
      .replace(/<p=\d+>/gi, '\n')   // 段落起点 → 换行
      .replace(/<\/>/g, '')         // <p=N>…</> 的空闭合
      .replace(RICH_TAG, '');
  }

  function pickText(line, lang) {
    if (!line) return '';
    const v = line[lang];
    if (v) return unescapeText(stripRich(v));
    return unescapeText(stripRich(line.zh || line.tw || line.en || line.ja || line.ko || ''));
  }
  function pickSpk(line, lang) {
    if (!line) return '';
    return stripRich(line['spk_' + lang] || line.spk_zh || '');
  }

  async function viewReader(id, opt) {
    opt = opt || {};
    if (opt.lang) S.lang = opt.lang;
    if (opt.compare !== undefined) S.compare = opt.compare || null;
    const entry = S.byId.get(id) || { id, title: id, chapter: '', category: '', tag: '', seq: 0, total: 1, langs: ['zh'] };
    document.title = `${entry.title} · 泰拉故事`;

    const rail = h('aside', { class: 'rail' });
    const main = h('section', { class: 'reader-main' });
    const bar = h('footer', { class: 'playerbar' });
    viewEl.innerHTML = '';
    viewEl.append(h('div', { class: 'reader' }, rail, main), bar);

    // ---- 章节树
    const railSearch = h('input', { type: 'search', placeholder: '检索目录…', autocomplete: 'off' });
    rail.append(
      h('div', { class: 'rail-search' }, h('div', { class: 'rtitle' }, '目录'), railSearch),
      h('div', { class: 'rail-body', id: 'railBody' }),
    );

    const openCats = new Set([entry.category]);
    const renderRail = (q) => {
      const body = $('#railBody', rail);
      body.innerHTML = '';
      const needle = (q || '').toLowerCase();
      if (needle) {
        let n = 0;
        for (const cat of S.tree) {
          const hits = [];
          for (const g of cat.groups) {
            for (const e of g.chapters) {
              if (`${e.title} ${e.chapter} ${e.tag} ${e.id}`.toLowerCase().includes(needle)) hits.push(e);
            }
          }
          if (!hits.length) continue;
          body.appendChild(h('div', { class: 'rail-group' }, cat.title));
          for (const e of hits.slice(0, 80)) {
            body.appendChild(h('button', {
              class: 'rail-chap' + (e.id === id ? ' is-cur' : ''),
              onclick: () => go('#/read/' + encodeURIComponent(e.id)),
            }, e.title));
            n++;
          }
        }
        if (!n) body.appendChild(h('div', { class: 'rail-hint' }, '没有匹配的章节'));
        return;
      }
      for (const cat of S.tree) {
        const open = openCats.has(cat.title);
        body.appendChild(h('button', {
          class: 'rail-cat' + (open ? ' is-open' : ''),
          onclick: () => { if (open) openCats.delete(cat.title); else openCats.add(cat.title); renderRail(''); },
        }, cat.title, h('b', {}, fmt(cat.count))));
        if (!open) continue;
        for (const g of cat.groups) {
          body.appendChild(h('div', { class: 'rail-group' }, g.title));
          const counts = new Map();
          for (const e of g.chapters) counts.set(e.title, (counts.get(e.title) || 0) + 1);
          for (const e of g.chapters) {
            const suf = counts.get(e.title) > 1 ? tagSuffix(e.tag) : '';
            body.appendChild(h('button', {
              class: 'rail-chap' + (e.id === id ? ' is-cur' : ''),
              title: e.tag,
              onclick: () => { if (e.id !== id) go('#/read/' + encodeURIComponent(e.id)); },
            }, e.title + suf));
          }
        }
      }
    };
    renderRail('');
    let railTimer = null;
    railSearch.addEventListener('input', (e) => {
      clearTimeout(railTimer);
      const v = e.target.value;
      railTimer = setTimeout(() => renderRail(v.trim()), 140);
    });

    // ---- 载入
    main.appendChild(h('div', { class: 'reader-inner' },
      h('div', { class: 'crumbs' }, h('span', {}, entry.category), h('span', { class: 'sep' }),
        h('span', {}, entry.chapter), h('span', { class: 'sep' }), h('span', {}, entry.tag || '—')),
      h('h1', { class: 'reader-title' }, entry.title),
      h('div', { class: 'reader-sub' }, entry.id),
      h('div', { class: 'skeleton', style: { padding: '40px 0' } }, h('div', { class: 'sk-line' }), h('div', { class: 'sk-line' }))));

    const data = await api.scene(id);
    if (!data.ok) {
      main.innerHTML = '';
      main.appendChild(h('div', { class: 'reader-inner' },
        h('div', { class: 'cat-empty' }, data.error || '读取失败')));
      return 'reader';
    }

    // ---- 过滤掉完全没有文本的行
    const lines = (data.lines || []).filter((l) => pickText(l, 'zh') || pickText(l, 'en') || (l.type === 'choice' && (l.options || []).length));
    const audioMap = new Map();
    if (data.audio && data.audio.items) for (const it of data.audio.items) audioMap.set(it.key, it);

    // ---- 播放器状态
    const R = {
      id,
      entry,
      lines,
      audioMap,
      active: 0,
      auto: false,
      playing: false,
      destroy() {
        clearTimeout(this._t);
        if (S.audio) { try { S.audio.pause(); } catch { /* noop */ } }
        document.removeEventListener('keydown', this.onKey);
      },
    };
    S.reader = R;

    // ---- 头部工具
    const langSel = h('select', { class: 'select' },
      ...LANGS.map((l) => h('option', { value: l.code, selected: l.code === S.lang }, l.label)));
    const cmpSel = h('select', { class: 'select' },
      h('option', { value: '' }, '无对照'),
      ...LANGS.filter((l) => l.code !== S.lang).map((l) => h('option', { value: l.code, selected: l.code === S.compare }, l.label)));
    const playAllBtn = h('button', { class: 'ghost', disabled: !audioMap.size, title: audioMap.size ? '' : '这一章还没有生成配音',
      onclick: () => { R.auto = true; updateBar(); playLine(R.active); } }, '连播全章');

    const head = h('div', {},
      h('div', { class: 'crumbs' }, h('span', {}, entry.category), h('span', { class: 'sep' }),
        h('span', {}, entry.chapter), h('span', { class: 'sep' }), h('span', {}, entry.tag || '—')),
      h('h1', { class: 'reader-title' }, entry.title),
      h('div', { class: 'reader-sub' }, entry.id),
      h('div', { class: 'reader-meta' },
        h('span', {}, '正文 ', h('b', {}, lines.length), ' 句'),
        h('span', {}, '配音 ', h('b', {}, audioMap.size), ' 句'),
        h('span', {}, '语言 ', h('b', {}, (entry.langs || ['zh']).map((x) => LANG_SHORT[x] || x).join(' / '))),
        h('span', {}, '演出数据 ', h('b', {}, entry.hasMedia ? '有' : entry.hasMedia === null ? '未知' : '无'))),
      h('div', { class: 'reader-tools' },
        h('span', { class: 'tool-label' }, '主语言'), langSel,
        h('span', { class: 'tool-label' }, '对照'), cmpSel,
        playAllBtn,
        h('span', { class: 'tool-note', id: 'cmpNote' }, ''),
      ));

    const linesBox = h('div', { class: 'lines' });
    const inner = h('div', { class: 'reader-inner' }, head, linesBox);
    main.innerHTML = '';
    main.appendChild(inner);

    /* ---- 滑轨结构单元 ----
       正文数据没有独立的「场景标题」字段。这里按段落切：screen（全屏过场文字）
       和 choice（选择点，一段连续出现的只算一个）必然起新段；其余按约 6 句一段，
       整章控制在 6–28 条。标签取段首句：「场景 · …」/「选择 · …」/「说话人 · 首句」。 */
    function readerRailMarks() {
      const rows = [...linesBox.querySelectorAll('.line[data-i]')].filter((r) => r.offsetHeight);
      if (!rows.length) return [];
      const lineAt = (k) => R.lines[Number(rows[k].dataset.i)] || {};
      const isStop = (l) => l.type === 'screen' || l.type === 'choice';
      const step = Math.max(3, Math.ceil(rows.length / 24));
      const starts = [];
      let last = -1e9;
      for (let k = 0; k < rows.length; k++) {
        const line = lineAt(k);
        const prev = k > 0 ? lineAt(k - 1) : {};
        const boundary = k === 0 || (isStop(line) && !isStop(prev)) || k - last >= step;
        if (boundary) { starts.push(k); last = k; }
      }
      /* 结构点太碎时按密度抽样（首尾必留） */
      let picked = starts;
      const cap = 48;
      if (starts.length > cap) {
        picked = [];
        for (let k = 0; k < cap; k++) picked.push(starts[Math.round((k * (starts.length - 1)) / (cap - 1))]);
      }
      return picked.map((k, idx) => {
        const line = lineAt(k);
        let label;
        if (line.type === 'choice') {
          const op = (line.options || [])[0];
          label = '选择 · ' + (cleanInline(pickText(op || {}, S.lang)) || String(idx + 1));
        } else if (line.type === 'screen') {
          label = '场景 · ' + (cleanInline(pickText(line, S.lang)) || String(idx + 1));
        } else {
          const spk = cleanInline(pickSpk(line, S.lang)) || '旁白';
          const txt = cleanInline(pickText(line, S.lang));
          label = `${spk} · ${txt || '……'}`;
        }
        return { label: clipText(label, 34), index: idx, y: docTop(rows[k]) };
      });
    }

    // ---- 行渲染
    function hasRealAlt() {
      if (!S.compare) return false;
      return lines.some((l) => {
        const a = pickText(l, S.compare);
        return a && a !== pickText(l, S.lang);
      });
    }
    function renderLines() {
      linesBox.innerHTML = '';
      const dual = hasRealAlt();
      const note = $('#cmpNote', main);
      if (note) {
        note.textContent = S.compare && !dual
          ? `这一章没有 ${LANG_SHORT[S.compare] || S.compare} 译文，已按${LANG_SHORT[S.lang] || S.lang}显示`
          : '';
      }
      R.lines.forEach((line, i) => {
        const text = pickText(line, S.lang);
        const altText = dual ? pickText(line, S.compare) : '';
        const alt = altText && altText !== text ? altText : '';
        const spk = pickSpk(line, S.lang);
        const isChoice = line.type === 'choice';
        const row = h('div', {
          class: 'line' + (isChoice ? ' choice' : '') + (spk ? '' : ' narr'),
          dataset: { i: String(i) },
          onclick: (e) => {
            if (e.target.closest('.choice-opt')) return;
            selectLine(i, { play: true });
          },
        });
        const head2 = h('div', { class: 'line-head' });
        const audioItem = audioMap.get(line.id);
        if (audioItem) {
          head2.appendChild(h('button', {
            class: 'line-audio', title: '播放这句',
            onclick: (e) => { e.stopPropagation(); playLine(i); },
          }, '▶'));
        }
        head2.appendChild(h('span', { class: 'line-speaker' }, spk || '旁白'));
        row.appendChild(head2);

        const body = h('div', { class: 'line-body' + (dual ? ' is-dual' : '') });
        if (isChoice) {
          const list = h('div', { class: 'choice-list' });
          (line.options || []).forEach((op, k) => {
            const t = pickText(op, S.lang) || pickText(op, 'zh');
            list.appendChild(h('div', { class: 'choice-opt', onclick: () => toast('选项分支未实现：' + t) },
              h('em', {}, String(k + 1).padStart(2, '0')), t));
          });
          body.appendChild(list);
        } else {
          body.appendChild(h('p', { class: 'line-text' }, text || '……'));
          if (dual) body.appendChild(h('p', { class: 'line-text alt' }, alt));
        }
        row.appendChild(body);
        row.appendChild(h('span', { class: 'line-idx' }, pad2(i + 1)));
        linesBox.appendChild(row);
      });
      markActive();
      /* 换语言 / 开对照会重建行，刻度 label 和 y 都要重算 */
      if (S.rail) S.rail.refresh();
    }

    // ---- 选中 / 进度
    let saveTimer = null;
    function markActive() {
      const rows = linesBox.children;
      for (let i = 0; i < rows.length; i++) rows[i].classList.toggle('is-active', i === R.active);
    }
    function selectLine(i, opt) {
      if (i < 0 || i >= R.lines.length) return;
      R.active = i;
      markActive();
      const row = linesBox.children[i];
      if (row && (!opt || opt.scroll !== false)) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
      updateBar();
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => { api.progressSet(id, { line: R.active, mode: 'read' }); }, 500);
      if (opt && opt.play) playLine(i);
    }

    // ---- 音频
    function ensureAudio() {
      if (!S.audio) {
        S.audio = new Audio();
        S.audio.preload = 'auto';
        S.audio.addEventListener('ended', () => {
          R.playing = false;
          if (R.auto) {
            const n = nextWithAudio(R.active + 1);
            if (n >= 0) playLine(n); else { R.auto = false; updateBar(); }
          } else updateBar();
        });
        S.audio.addEventListener('error', () => { R.playing = false; updateBar(); });
      }
      return S.audio;
    }
    function nextWithAudio(from) {
      for (let i = from; i < R.lines.length; i++) if (audioMap.get(R.lines[i].id)) return i;
      return -1;
    }
    function playLine(i) {
      const item = audioMap.get(R.lines[i].id);
      R.active = i;
      markActive();
      const row = linesBox.children[i];
      if (row) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
      if (!item) { if (R.auto) { const n = nextWithAudio(i + 1); if (n >= 0) setTimeout(() => playLine(n), 260); } return; }
      const el = ensureAudio();
      el.src = api.audioUrl(id, item.file);
      el.playbackRate = S.rate;
      el.currentTime = 0;
      R.playing = true;
      el.play().catch(() => { R.playing = false; updateBar(); toast('这句音频打不开'); });
      updateBar();
      api.progressSet(id, { line: i, mode: 'read' });
    }
    function togglePlay() {
      const el = S.audio;
      if (el && !el.paused) { el.pause(); R.playing = false; updateBar(); return; }
      if (el && el.src && el.currentTime > 0 && el.currentTime < (el.duration || 0)) {
        el.play().catch(() => { /* noop */ });
        R.playing = true; updateBar(); return;
      }
      playLine(R.active);
    }

    // ---- 底部条
    const barNow = h('div', { class: 'pb-now', id: 'pbNow' }, '—');
    const barCount = h('div', { class: 'pb-count' }, `0 / ${R.lines.length}`);
    const barFill = h('i');
    const barTrack = h('div', { class: 'pb-track', onclick: (e) => {
      const r = e.currentTarget.getBoundingClientRect();
      const ratio = clamp((e.clientX - r.left) / r.width, 0, 1);
      selectLine(Math.round(ratio * (R.lines.length - 1)));
    } }, barFill);
    const btnPrev = h('button', { class: 'pb-btn', title: '上一句', onclick: () => selectLine(R.active - 1, { play: true }) }, '◀');
    const btnPlay = h('button', { class: 'pb-btn main', title: '播放 / 暂停', onclick: togglePlay }, '▶');
    const btnNext = h('button', { class: 'pb-btn', title: '下一句', onclick: () => selectLine(R.active + 1, { play: true }) }, '▶|');
    const btnRate = h('button', { class: 'pb-btn', title: '语速', onclick: () => {
      S.rate = S.rate === 1 ? 1.25 : S.rate === 1.25 ? 0.85 : S.rate === 0.85 ? 1.5 : 1;
      btnRate.textContent = S.rate + '×';
      if (S.audio) S.audio.playbackRate = S.rate;
    } }, '1×');
    const btnAuto = h('button', { class: 'pb-btn', title: '连播', onclick: () => { R.auto = !R.auto; updateBar(); } }, 'A');

    bar.append(
      h('div', { class: 'pb-group' }, btnPrev, btnPlay, btnNext, btnRate, btnAuto),
      h('div', { class: 'pb-mid' },
        h('div', { class: 'pb-line' }, barNow, barCount),
        barTrack),
      h('div', { class: 'pb-group' },
        h('button', { class: 'ghost', onclick: () => { R.auto = true; updateBar(); playLine(0); } }, '从头播放'),
        h('button', { class: 'ghost', title: '切换到演出模式', disabled: !(S.api.caps.media && entry.hasMedia !== false),
          onclick: () => openStage(id) }, '演出')),
    );

    function updateBar() {
      const line = R.lines[R.active];
      const spk = pickSpk(line, S.lang);
      const text = pickText(line, S.lang);
      barNow.innerHTML = '';
      barNow.append(h('b', {}, spk || '旁白'), text.length > 46 ? text.slice(0, 46) + '…' : text);
      barCount.textContent = `${R.active + 1} / ${R.lines.length}`;
      barFill.style.width = `${((R.active + 1) / Math.max(1, R.lines.length)) * 100}%`;
      btnPlay.textContent = R.playing ? 'Ⅱ' : '▶';
      btnAuto.classList.toggle('is-on', R.auto);
      const autoBtn = $('#autoBtn', main);
      if (autoBtn) { autoBtn.textContent = R.auto ? '开' : '关'; autoBtn.classList.toggle('is-on', R.auto); }
      btnPrev.disabled = R.active <= 0;
      btnNext.disabled = R.active >= R.lines.length - 1;
    }

    // ---- 语言切换
    langSel.addEventListener('change', (e) => {
      S.lang = e.target.value;
      if (S.compare === S.lang) S.compare = null;
      cmpSel.value = S.compare || '';
      renderLines();
    });
    cmpSel.addEventListener('change', (e) => {
      S.compare = e.target.value || null;
      renderLines();
    });

    // ---- 键盘
    R.onKey = (e) => {
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA')) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === ' ') { e.preventDefault(); togglePlay(); }
      else if (e.key === 'ArrowRight' || e.key === 'ArrowDown' || e.key === 'j') { e.preventDefault(); selectLine(R.active + 1, { play: true }); }
      else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp' || e.key === 'k') { e.preventDefault(); selectLine(R.active - 1, { play: true }); }
      else if (e.key === 'a' || e.key === 'A') { R.auto = !R.auto; updateBar(); }
    };
    document.addEventListener('keydown', R.onKey);

    // ---- 首次渲染 + 恢复进度
    renderLines();
    const saved = (S.progress.scenes || {})[id];
    const wantLine = opt.line != null && Number.isFinite(opt.line) ? opt.line
      : (saved && Number.isFinite(saved.line) ? saved.line : 0);
    R.active = clamp(wantLine, 0, Math.max(0, lines.length - 1));
    markActive();
    updateBar();
    if (R.active > 0) {
      const row = linesBox.children[R.active];
      if (row) setTimeout(() => row.scrollIntoView({ block: 'center' }), 60);
    }
    // 章节树里的当前项滚到可见
    const cur = $('.rail-chap.is-cur', rail);
    if (cur) setTimeout(() => cur.scrollIntoView({ block: 'center' }), 30);
    // 打开即记一次位置：只翻看不点也能记住读到哪
    api.progressSet(id, { line: R.active, mode: 'read' });
    attachPageRail({
      name: 'read',
      ariaLabel: '正文结构滑轨',
      /* 底部播放条 78px 固定，轨道让开它 */
      bottom: bar.offsetHeight || 78,
      marks: readerRailMarks,
    });
    document.title = `${entry.title} · 泰拉故事`;
    return 'reader';
  }

  /* ==========================================================
     9. 立绘定位
     ========================================================== */
  function parseActorId(id) {
    const raw = String(id || '');
    const hash = raw.indexOf('#');
    if (hash < 0) return { group: raw, sub: '', v: '' };
    const group = raw.slice(0, hash);
    const rest = raw.slice(hash + 1);
    const dollar = rest.indexOf('$');
    if (dollar < 0) return { group, sub: rest, v: '' };
    return { group, sub: rest.slice(0, dollar), v: rest.slice(dollar + 1) || '1' };
  }

  /** actor.json 条目 -> { body, face, rect, meta, candidates } */
  function actorPlan(actor, locator) {
    const { group, sub, v } = parseActorId(actor && actor.id);
    const meta = (locator || {})[group] || null;
    let body = null, face = null, rect = null;
    if (meta) {
      const arr = meta.array || [];
      let entry = null;
      if (sub) {
        const want = [`${sub}$${v || '1'}`, `${sub}$1`, `${group}_${sub}`, `${sub}`];
        entry = arr.find((a) => want.includes(a.name))
          || arr.find((a) => String(a.name || '').startsWith(`${sub}$`))
          || arr.find((a) => String(a.name || '').startsWith(`${group}_${sub}`))
          || null;
      }
      if (!entry) entry = arr[0] || null;
      const grp = (meta.groups || []).find((g) => g && g.mode === 'face_overlay' && g.base);
      if (grp) {
        body = `assets/avg/characters/${grp.base}.png`;
        rect = grp.faceRect || null;
        if (entry && entry.face) face = `assets/avg/characters/${entry.face}.png`;
      } else if (entry && entry.image) {
        body = `assets/avg/characters/${entry.image}.png`;
      }
    }
    const fromRes = relFromResource(actor && actor.resource);
    if (!body) body = fromRes;
    // 老式立绘：characters/<group>/<group>.png 平铺（没有 $N）
    const flat = group ? `assets/avg/characters/${group}/${group}.png` : null;
    return { group, sub, meta, body, face, rect, fallback: fromRes, flat };
  }

  const imgCache = new Map();

  /** 立绘的候选 URL 列表（本地/CDN 都交给 assetUrl，protocol 内部兜底） */
  function actorCandidates(plan) {
    return [plan.body, plan.flat, plan.fallback]
      .filter((v, i, a) => v && a.indexOf(v) === i)
      .map((r) => api.assetUrl(r));
  }
  function loadImage(urls, timeoutMs) {
    const list = (urls || []).filter(Boolean);
    if (!list.length) return Promise.resolve(null);
    const key = list.join('|');
    if (imgCache.has(key)) return imgCache.get(key);
    const p = new Promise((resolve) => {
      let i = 0;
      let settled = false;
      const finish = (v) => { if (!settled) { settled = true; clearTimeout(timer); resolve(v); } };
      // 图片卡住（CDN 抽风 / 本地缺失）时也要往下走，别把整段演出堵死
      const timer = setTimeout(() => finish(null), timeoutMs || 16000);
      const next = () => {
        if (settled) return;
        if (i >= list.length) return finish(null);
        const url = list[i++];
        const im = new Image();
        try { im.decoding = 'async'; } catch { /* noop */ }
        im.onload = () => finish({ img: im, url });
        im.onerror = next;
        im.src = url;
      };
      next();
    });
    imgCache.set(key, p);
    // 立绘单张 3MB，跨章缓存别无限长；超了就整体清空，浏览器 HTTP 缓存还在
    if (imgCache.size > 140) {
      imgCache.clear();
      imgCache.set(key, p);
    }
    return p;
  }

  /* ==========================================================
     10. 音效层 sfx：每个 channel 一个 <audio>，和 voice / music 完全隔离
     ----------------------------------------------------------
     data/library/sfx/<sceneId>.json 的 cues[]：
       at     演出数据 graph.lines 的下标（推进到该行时触发）
       path   相对 data/assets/ 的路径，无扩展名 → <path>.mp3
       path=null      上游没有这个音效，静默跳过
       stop:true      停掉该 channel（fadetime 淡出）
       channel        同 channel 后一条覆盖前一条；'' 是默认 channel
       loop           循环到 stop / 换章
     ========================================================== */
  class SfxPlayer {
    constructor() {
      this.enabled = true;
      this.byAt = new Map();
      this.pool = new Map();      // channel -> HTMLAudioElement
      this.active = new Map();    // channel -> { el, key, loop, at }
      this.fades = new Map();     // channel -> intervalId
      this.deferred = [];         // 同一 at 里"play 完紧跟 stop"的 stop，延后一行执行
      this.timers = new Set();
      this.log = [];
      this.stats = { play: 0, stop: 0, missing: 0 };
      this.onChange = null;
    }

    setCues(cues) {
      this.byAt = new Map();
      for (const c of cues || []) {
        if (!c || !Number.isFinite(Number(c.at))) continue;
        const at = Number(c.at);
        const arr = this.byAt.get(at) || [];
        arr.push(c);
        this.byAt.set(at, arr);
      }
    }

    element(ch) {
      let el = this.pool.get(ch);
      if (!el) {
        el = new Audio();
        el.preload = 'auto';
        // 一次性音效播完就从 active 里摘掉（循环的不回 ended，除非被 stop）
        el.addEventListener('ended', () => {
          for (const [k, a] of [...this.active]) {
            if (a.el === el) this.active.delete(k);
          }
          this.emit();
        });
        this.pool.set(ch, el);
      }
      return el;
    }

    clearFade(ch) {
      const t = this.fades.get(ch);
      if (t) { clearInterval(t); this.fades.delete(ch); }
    }

    /** 推进到某一行：先补上一批延后的 stop，再执行这一行的音效 */
    triggerAt(at) {
      if (this.deferred.length) {
        const q = this.deferred;
        this.deferred = [];
        for (const s of q) this.stop(s.channel, s.fadetime, s.at);
      }
      const list = this.byAt.get(at);
      if (!list || !list.length) return;
      const playedHere = new Set();
      for (const c of list) {
        const ch = c.channel || '';
        if (c.stop) {
          // 同一 at 的 play→stop（剧本是"这一行之后停"），延后一行，免得刚起播就被掐掉
          if (playedHere.has(ch)) { this.deferred.push(c); continue; }
          this.stop(ch, c.fadetime, c.at);
        } else {
          playedHere.add(ch);
          this.play(c);
        }
      }
    }

    play(c) {
      this.stats.play += 1;
      this.logEvent({ state: 'play', key: c.key, channel: c.channel || '', at: c.at, loop: !!c.loop });
      if (!this.enabled) return;
      if (c.path == null) { this.stats.missing += 1; this.logEvent({ state: 'missing', key: c.key, at: c.at }); return; }
      const ch = c.channel || '';
      const el = this.element(ch);
      this.clearFade(ch);
      try { el.pause(); } catch { /* 还没握手 */ }
      el.src = api.assetUrl(`assets/${c.path}.mp3`);
      el.loop = !!c.loop;
      // 剧本里 playsound(volume=0) + SoundVolume 渐入很常见，而 SoundVolume 没进 sfx 数据，
      // 这里给 0 一个可听的默认值，否则 bgs 环境音会整条静音
      const g = Number(c.volume);
      el.volume = clamp((Number.isFinite(g) && g > 0 ? g : 0.7) * 0.9, 0, 1);
      try { el.currentTime = 0; } catch { /* noop */ }
      const go = () => {
        const p = el.play();
        if (p && p.catch) p.catch(() => { /* 缺文件/被策略挡：静默 */ });
      };
      if (Number(c.delay) > 0) {
        const t = setTimeout(go, Number(c.delay) * 1000);
        this.timers.add(t);
      } else go();
      this.active.set(ch, { el, key: c.key, loop: !!c.loop, at: c.at });
      this.emit();
    }

    stop(ch, fadetime, at) {
      const act = this.active.get(ch);
      if (act) this.stats.stop += 1;
      this.logEvent({ state: 'stop', channel: ch || '', fadetime: Number(fadetime) || 0, at: at != null ? at : (act ? act.at : null) });
      if (!act) return;
      this.active.delete(ch);
      const el = act.el;
      this.clearFade(ch);
      const fade = Number(fadetime) || 0;
      if (fade <= 0.05) { this.hardStop(el); this.emit(); return; }
      const v0 = el.volume || 0.9;
      const t0 = performance.now();
      const timer = setInterval(() => {
        const k = 1 - (performance.now() - t0) / (fade * 1000);
        if (k <= 0) {
          this.clearFade(ch);
          this.hardStop(el);
          try { el.volume = v0; } catch { /* noop */ }
          this.emit();
          return;
        }
        try { el.volume = clamp(v0 * k, 0, 1); } catch { /* noop */ }
      }, 40);
      this.fades.set(ch, timer);
    }

    hardStop(el) {
      if (!el) return;
      try { el.pause(); el.currentTime = 0; } catch { /* noop */ }
    }

    stopAll() {
      for (const ch of [...this.active.keys()]) this.stop(ch, 0);
      for (const ch of this.pool.keys()) { this.clearFade(ch); this.hardStop(this.pool.get(ch)); }
      this.active.clear();
      this.deferred = [];
      this.emit();
    }

    setEnabled(v) {
      this.enabled = !!v;
      if (!this.enabled) this.stopAll();
      this.emit();
    }

    destroy() {
      this.stopAll();
      for (const t of this.timers) clearTimeout(t);
      this.timers.clear();
    }

    logEvent(e) {
      e.t = Date.now();
      this.log.push(e);
      if (this.log.length > 120) this.log.shift();
    }

    emit() { if (this.onChange) this.onChange(this); }

    snapshot() {
      return {
        enabled: this.enabled,
        active: [...this.active.entries()].map(([ch, a]) => ({ ch, key: a.key, loop: a.loop, at: a.at })),
        log: this.log.slice(-8),
      };
    }
  }

  /* ==========================================================
     10b. 演出模式 · 舞台
     ========================================================== */
  const CUES = ['background', 'slot', 'actors', 'image', 'illustration', 'image-effect',
    'image-wait', 'image-tween', 'image-flash', 'cg-item', 'cg-clear', 'mosaic',
    'mosaic-tween', 'item', 'music', 'blocker', 'curtain', 'camera-shake', 'camerashake'];

  class StagePlayer {
    constructor(host) {
      this.host = host;
      this.cues = [];
      this.idx = 0;
      this.gen = 0;
      this.busy = false;
      this.waitingText = false;
      this.typing = false;
      this.auto = false;
      this.speed = 1;
      this.lang = 'zh';
      this.locator = {};
      this.chars = new Map();
      this.items = new Map();
      this.focus = null;
      this.bgCur = 0;
      this.cgCur = 0;
      this.pending = 0;
      this.dead = false;
      this.timers = new Set();
      this.onHud = null;
      this.onEnd = null;
      /* ---- 逐句配音 ---- */
      this.voiceEl = null;        // 独立 <audio>：绝不和 BGM 共用一个元素
      this.voiceOn = true;
      this.voiceMap = new Map();  // line.id -> index.json items[i]
      this.sceneId = '';
      this.voicePlaying = false;
      this.voicePending = false;
      this.voiceItem = null;
      this.curLine = null;
      this.voiceEndedAt = 0;
      this.voiceTimer = null;
      this.voiceGuard = null;
      this.onVoice = null;
      this.voiceLog = [];         // 自测用：最近若干条配音事件
      /* ---- 音效 ---- */
      this.sfx = new SfxPlayer();
      this.sfxOn = true;

      this.frame = h('div', { class: 'stage-frame' });
      this.shakeBox = h('div', { class: 'stage-shake' });
      this.stage = h('div', { class: 'stage' });
      this.shakeBox.appendChild(this.stage);
      this.frame.appendChild(this.shakeBox);
      host.innerHTML = '';
      host.appendChild(this.frame);

      this.bgLayer = h('div', { class: 'ly ly-bg' });
      this.bgImg = [h('img', { alt: '' }), h('img', { alt: '' })];
      for (const im of this.bgImg) { im.style.opacity = '0'; this.bgLayer.appendChild(im); }
      this.mosaicLayer = h('div', { class: 'ly ly-mosaic' });
      this.charsLayer = h('div', { class: 'ly ly-chars' });
      this.cgLayer = h('div', { class: 'ly ly-cg' });
      this.cgImg = [h('img', { alt: '' }), h('img', { alt: '' })];
      for (const im of this.cgImg) { im.style.opacity = '0'; this.cgLayer.appendChild(im); }
      this.extraLayer = h('div', { class: 'ly ly-extra' });
      this.flashLayer = h('div', { class: 'ly ly-flash' });
      this.blockLayer = h('div', { class: 'ly ly-blocker' });
      this.screenLayer = h('div', { class: 'screen-text' });
      // 对齐游戏：没有对话框，只有底部渐变 + 「名字 正文」同一行
      this.dlgName = h('span', { class: 'dlg-name' });
      this.dlgText = h('span', { class: 'dlg-text' });
      this.dlgLine = h('div', { class: 'dlg-line' }, this.dlgName, this.dlgText);
      this.dlgBox = h('div', { class: 'dlg-box' }, this.dlgLine);
      this.dlgChoices = h('div', { class: 'dlg-choices' });
      this.dlg = h('div', { class: 'dlg hidden' },
        h('div', { class: 'dlg-shade' }), this.dlgBox, this.dlgChoices);
      this.stage.append(this.bgLayer, this.mosaicLayer, this.charsLayer, this.cgLayer,
        this.extraLayer, this.screenLayer, this.flashLayer, this.blockLayer, this.dlg);

      this.resize = this.resize.bind(this);
      window.addEventListener('resize', this.resize);
      if (window.ResizeObserver) {
        this.ro = new ResizeObserver(() => this.resize());
        this.ro.observe(host);
      }
      this.resize();
    }

    destroy() {
      this.dead = true;
      this.gen++;
      this.clearTimers();
      this.stopVoice({ keepStatus: true });
      this.sfx.destroy();
      window.removeEventListener('resize', this.resize);
      if (this.ro) this.ro.disconnect();
      if (this.musicEl) { try { this.musicEl.pause(); } catch { /* noop */ } }
    }

    /* ---------- 音效 ---------- */
    setSfx(cues) { this.sfx.setCues(cues); }
    setSfxOn(v) {
      this.sfxOn = !!v;
      this.sfx.setEnabled(this.sfxOn);
    }

    /* ---------- 逐句配音 ---------- */
    setVoice(map, sceneId) {
      this.voiceMap = map || new Map();
      this.sceneId = sceneId || '';
      this.voiceLog = [];
    }

    ensureVoice() {
      if (!this.voiceEl) {
        this.voiceEl = new Audio();
        this.voiceEl.preload = 'auto';
        this.voiceEl.addEventListener('ended', () => this.handleVoiceEnd('ended'));
        this.voiceEl.addEventListener('error', () => this.handleVoiceEnd('error'));
        this.voiceEl.addEventListener('playing', () => {
          this.voicePending = false;
          this.voicePlaying = true;
          this.emitVoice();
        });
      }
      return this.voiceEl;
    }

    /** 关键：切句/跳转/关开关一律 pause + currentTime = 0，避免两句叠在一起 */
    stopVoice(opt) {
      clearTimeout(this.voiceTimer);
      clearTimeout(this.voiceGuard);
      this.voiceTimer = null;
      this.voiceGuard = null;
      const was = this.voicePlaying || this.voicePending;
      if (this.voiceEl) {
        try {
          this.voiceEl.pause();
          this.voiceEl.currentTime = 0;
        } catch { /* 还没握手完 */ }
      }
      this.voicePlaying = false;
      this.voicePending = false;
      if (was) this.voiceEndedAt = performance.now();
      if (!(opt && opt.keepStatus)) this.emitVoice();
    }

    emitVoice() {
      if (this.onVoice) {
        this.onVoice({
          on: this.voiceOn,
          playing: this.voicePlaying,
          pending: this.voicePending,
          item: this.voiceItem,
          speaker: this.curLine ? pickSpk(this.curLine, this.lang) : '',
        });
      }
    }

    /**
     * 推进到一句台词时调：命中 index.json 就播，没命中静默跳过。
     * 上一句如果还在播，先 pause + 归零，再按 200ms 间隙起下一句。
     */
    playVoice(line) {
      this.stopVoice({ keepStatus: true });
      this.curLine = line || null;
      const item = line && this.voiceMap.get(line.id);
      this.voiceItem = item || null;
      this.emitVoice();
      if (!item || !this.voiceOn) {
        this.voiceLog.push({ at: Date.now(), key: line && line.id, state: item ? 'off' : 'none' });
        if (this.voiceLog.length > 80) this.voiceLog.shift();
        return;
      }
      const now = performance.now();
      // 两句之间留 150–250ms 间隙（实测端到端 ~160–230ms），别硬切
      const since = this.voiceEndedAt ? now - this.voiceEndedAt : Infinity;
      const gap = since < 3000 ? clamp(150 - since, 110, 150) : 0;
      this.voicePending = true;
      this.voiceTimer = setTimeout(() => {
        this.voiceTimer = null;
        if (this.dead || !this.voiceOn) { this.voicePending = false; return; }
        const el = this.ensureVoice();
        el.src = api.audioUrl(this.sceneId, item.file);
        el.currentTime = 0;
        const p = el.play();
        // 播放兜底：数据缺失/解码失败也要能继续推进
        this.voiceGuard = setTimeout(() => this.handleVoiceEnd('guard'),
          Math.round((num(item.dur, 4) + 2.5) * 1000));
        if (p && p.catch) {
          p.catch(() => this.handleVoiceEnd('play-failed'));
        }
      }, gap);
      this.voiceLog.push({ at: Date.now(), key: line.id, state: 'play', file: item.file, dur: item.dur });
      if (this.voiceLog.length > 80) this.voiceLog.shift();
    }

    handleVoiceEnd(reason) {
      clearTimeout(this.voiceGuard);
      this.voiceGuard = null;
      const was = this.voicePlaying || this.voicePending;
      this.voicePlaying = false;
      this.voicePending = false;
      if (was) this.voiceEndedAt = performance.now();
      this.emitVoice();
      // 自动播：配音播完就推进（下一句起播自己会留 150–220ms 间隙）
      if (this.auto && this.waitingText && !this.typing) this.scheduleAuto(0, true);
      if (this.voiceLog.length) this.voiceLog[this.voiceLog.length - 1].end = reason || 'ended';
    }

    setVoiceOn(v) {
      this.voiceOn = !!v;
      if (!this.voiceOn) {
        this.stopVoice();
      } else if (this.waitingText && this.curLine) {
        this.playVoice(this.curLine);
      }
      this.emitVoice();
    }

    clearTimers() {
      for (const t of this.timers) clearTimeout(t);
      this.timers.clear();
      clearInterval(this.typeTimer);
      clearTimeout(this.autoTimer);
    }
    sleep(ms) {
      return new Promise((r) => {
        const t = setTimeout(() => { this.timers.delete(t); r(); }, ms);
        this.timers.add(t);
      });
    }
    async track(p) {
      this.pending++;
      try { return await p; } finally { this.pending--; }
    }

    resize() {
      const w = this.host.clientWidth, hgt = this.host.clientHeight;
      if (!w || !hgt) return;
      const k = Math.min(w / STAGE_W, hgt / STAGE_H);
      this.stage.style.transform = `scale(${k})`;
      this.frame.style.width = Math.round(STAGE_W * k) + 'px';
      this.frame.style.height = Math.round(STAGE_H * k) + 'px';
    }

    hud() { if (this.onHud) this.onHud({ idx: this.idx, total: this.cues.length, waiting: this.waitingText }); }

    async settle() {
      for (let i = 0; i < 240 && this.pending > 0; i++) await this.sleep(40);
      if (this.typing) this.completeTyping();
      await this.sleep(160);
    }

    load(lines) { this.cues = lines || []; this.idx = 0; this.hud(); }

    /** 跳转前把这段要用的图并发拉一遍：6 路并发，别一张张串行等 */
    async prefetch(upTo) {
      const lists = new Map();      // 缓存 key -> 候选 URL 列表（与 loadImage 对齐）
      const add = (arr) => {
        const clean = (arr || []).filter(Boolean);
        if (clean.length) lists.set(clean.join('|'), clean);
      };
      const addOne = (rel) => { if (rel) add([api.assetUrl(rel)]); };
      for (let k = 0; k < upTo && k < this.cues.length; k++) {
        const line = this.cues[k];
        if (!line || line.type !== 'media') continue;
        const m = line.media || {};
        if (m.type === 'background' || m.type === 'image' || m.type === 'illustration'
          || m.type === 'image-effect' || m.type === 'cg-item' || m.type === 'item') {
          addOne(relFromResource(m.resource));
        } else if (m.type === 'mosaic') {
          for (const t of m.tiles || []) addOne(relFromResource(t));
        } else if (m.type === 'slot' || m.type === 'actors') {
          for (const a of m.actors || []) add(actorCandidates(actorPlan(a, this.locator)));
        }
      }
      const queue = [...lists.values()];
      let i = 0;
      const worker = async () => {
        while (i < queue.length) { const arr = queue[i++]; await loadImage(arr); }
      };
      await Promise.all(Array.from({ length: Math.min(6, queue.length) }, worker));
    }

    /* ---------- 状态复位 ---------- */
    resetVisual() {
      this.instantMode = true;
      this.stopVoice({ keepStatus: true });
      this.sfx.stopAll();
      this.curLine = null;
      this.stage.classList.add('instant');
      for (const [, rec] of this.chars) rec.el.remove();
      this.chars.clear();
      this.items.clear();
      this.extraLayer.innerHTML = '';
      this.mosaicLayer.innerHTML = '';
      for (const im of this.bgImg) { im.style.opacity = '0'; }
      for (const im of this.cgImg) { im.style.opacity = '0'; im.removeAttribute('src'); }
      this.flashLayer.style.opacity = '0';
      this.blockLayer.style.opacity = '0';
      this.screenLayer.classList.remove('show');
      this.screenLayer.textContent = '';
      this.dlg.classList.add('hidden');
      this.dlg.classList.remove('choices');
      this.dlgChoices.innerHTML = '';
      this.focus = null;
      this.bgUrl = null;
      this.cgUrl = null;
      this.typing = false;
      this.waitingText = false;
      clearInterval(this.typeTimer);
      clearTimeout(this.autoTimer);
      void this.stage.offsetWidth;
    }

    /* ---------- 背景 ---------- */
    async setBackground(m) {
      if (!m || !m.resource) {              // resource=null = 黑场
        for (const im of this.bgImg) im.style.opacity = '0';
        this.bgUrl = null;
        return;
      }
      const rel = relFromResource(m.resource);
      const got = await this.track(loadImage([api.assetUrl(rel)]));
      if (!got || this.dead) return;
      const layout = m.layout || {};
      const img = got.img;
      const cover = layout.fit === 'coverall';
      const base = cover
        ? Math.max(STAGE_W / img.naturalWidth, STAGE_H / img.naturalHeight)
        : Math.min(STAGE_W / img.naturalWidth, STAGE_H / img.naturalHeight);
      const kx = base * num(layout.xscale, 1);
      const ky = base * num(layout.yscale, 1);
      const w = img.naturalWidth * kx, hh = img.naturalHeight * ky;
      const x = (STAGE_W - w) / 2 + num(layout.x, 0);
      const y = (STAGE_H - hh) / 2 + num(layout.y, 0);
      const inc = this.bgImg[1 - this.bgCur];
      const cur = this.bgImg[this.bgCur];
      inc.style.transition = 'none';
      inc.style.left = x + 'px'; inc.style.top = y + 'px';
      inc.style.width = w + 'px'; inc.style.height = hh + 'px';
      inc.src = got.url;
      inc.style.transform = 'none';
      inc.style.opacity = '1';
      void inc.offsetWidth;
      inc.style.transition = '';
      if (cur !== inc) cur.style.opacity = '0';
      this.bgCur = 1 - this.bgCur;
      this.bgUrl = got.url;
      this.bgBox = { x, y, w, h: hh };
    }

    /* ---------- CG ---------- */
    async setCG(m) {
      const rel = relFromResource(m && m.resource);
      if (!rel) return;
      const got = await this.track(loadImage([api.assetUrl(rel)]));
      if (!got || this.dead) return;
      const img = got.img;
      const k = Math.max(STAGE_W / img.naturalWidth, STAGE_H / img.naturalHeight);
      const w = img.naturalWidth * k, hh = img.naturalHeight * k;
      const x = (STAGE_W - w) / 2, y = (STAGE_H - hh) / 2;
      const inc = this.cgImg[1 - this.cgCur];
      const cur = this.cgImg[this.cgCur];
      inc.style.transition = 'none';
      inc.style.left = x + 'px'; inc.style.top = y + 'px';
      inc.style.width = w + 'px'; inc.style.height = hh + 'px';
      inc.src = got.url;
      inc.style.transform = 'none';
      inc.style.opacity = '1';
      void inc.offsetWidth;
      inc.style.transition = '';
      if (cur !== inc) cur.style.opacity = '0';
      this.cgCur = 1 - this.cgCur;
      this.cgUrl = got.url;
    }

    clearCG() {
      for (const im of this.cgImg) im.style.opacity = '0';
      this.cgUrl = null;
      // 道具层（cg-item）也要清。原剧本里是 [hidecgitem]，
      // 数据侧把它转成了 cg-clear；只清 CG 图片层的话，
      // 像「越野车车窗框」这种覆盖全屏的道具会一直留在画面上。
      if (this.items) {
        for (const [, el] of this.items) el.remove();
        this.items.clear();
      }
    }

    /* ---------- 立绘 ---------- */
    async setActor(rawSlot, actor) {
      if (!actor) return;
      const slot = String(rawSlot);
      const plan = actorPlan(actor, this.locator);
      const prev = this.chars.get(slot);
      // 同一身体、只换表情 -> 只交叉淡入脸
      if (prev && prev.body === plan.body && prev.el.isConnected) {
        if (plan.face && prev.face !== plan.face) {
          const fgot = await this.track(loadImage([api.assetUrl(plan.face)]));
          if (fgot && prev.faceEl) {
            if (!this.instantMode) {
              prev.faceEl.style.opacity = '0';
              await this.sleep(120);
            }
            prev.faceEl.src = fgot.url;
            prev.faceEl.style.opacity = '1';
            prev.face = plan.face;
          }
        }
        if (plan.meta) { prev.meta = plan.meta; }
        this.applyFocus(this.focus);
        return;
      }
      const cands = actorCandidates(plan);
      const got = await this.track(loadImage(cands));
      if (!got || this.dead) return;
      const img = got.img;
      const meta = plan.meta || {};
      const size = meta.size || { x: 1150, y: 1150 };
      const pos = meta.pos || { x: 0, y: 0 };
      const k = num(size.x, 1150) / img.naturalWidth;
      const w = img.naturalWidth * k, hh = img.naturalHeight * k;
      const s = normSlot(slot) || 'm';
      const cx = (POS_X[s] ?? 640) + num(pos.x, 0);
      // PRTS 的 restPosition：
      //   x = slotX - width/2 + pos.x
      //   y = 720 - height/2 - pos.y
      // 即「按垂直中心定位」。早先用「底边 = size.y + pos.y」，
      // 立绘整体偏低约 70px，看起来像被裁掉半截。
      const ty = 720 - hh / 2 - num(pos.y, 0);

      const el = h('div', { class: 'actor enter' });
      el.style.left = (cx - w / 2) + 'px';
      el.style.top = ty + 'px';
      el.style.width = w + 'px';
      el.style.height = hh + 'px';
      const bodyEl = h('img', { class: 'body', src: got.url, alt: '' });
      el.appendChild(bodyEl);
      let faceEl = null;
      if (plan.face && plan.rect) {
        faceEl = h('img', { class: 'face', alt: '' });
        faceEl.style.left = plan.rect.x * k + 'px';
        faceEl.style.top = plan.rect.y * k + 'px';
        faceEl.style.width = plan.rect.w * k + 'px';
        faceEl.style.height = plan.rect.h * k + 'px';
        faceEl.style.opacity = '0';
        el.appendChild(faceEl);
      }
      if (prev) this.dropActor(prev, true, false);
      this.charsLayer.appendChild(el);
      this.chars.set(slot, { el, body: plan.body, face: plan.face, faceEl, meta: plan.meta });
      if (plan.face && faceEl) {
        const fgot = await this.track(loadImage([api.assetUrl(plan.face)]));
        if (fgot) { faceEl.src = fgot.url; faceEl.style.opacity = '1'; }
      }
      // 进场：下一帧去掉 .enter；后台标签页 rAF 会被暂停，再兜一个定时器
      requestAnimationFrame(() => requestAnimationFrame(() => el.classList.remove('enter')));
      setTimeout(() => el.classList.remove('enter'), 90);
      this.applyFocus(this.focus);
    }

    dropActor(rec, animate, keepNode) {
      if (!rec) return;
      if (animate) {
        rec.el.classList.add('leaving');
        setTimeout(() => { if (!keepNode) rec.el.remove(); }, 640);
      } else rec.el.remove();
    }

    removeActor(rawSlot, animate) {
      const slot = String(rawSlot);
      const rec = this.chars.get(slot);
      if (!rec) return;
      this.chars.delete(slot);
      this.dropActor(rec, animate !== false);
    }

    /* 清空全部立绘。
       剧本里 [charslot]（不带 slot/name）和旧的 [Character] 都是「清场」语义，
       数据里表现为 slot/actors cue 的 actors 为空且 slot 为 null —— 不处理的话
       换幕之后上一幕的人物会一直留在画面上。 */
    clearActors(animate) {
      if (!this.chars.size) return;
      for (const [slot, rec] of [...this.chars]) {
        this.chars.delete(slot);
        this.dropActor(rec, animate !== false);
      }
    }

    applyFocus(focus) {
      this.focus = focus;
      let keep = null;
      if (typeof focus === 'number') keep = new Set([normSlot(String(focus))]);
      else if (Array.isArray(focus) && focus.length) keep = new Set(focus.map((f) => normSlot(String(f))));
      for (const [slot, rec] of this.chars) {
        const n = normSlot(slot);
        rec.el.classList.toggle('dim', !!keep && !keep.has(n));
      }
    }

    /* ---------- 杂项图层 ---------- */
    async setMosaic(m) {
      this.mosaicLayer.innerHTML = '';
      const lay = m.layout || {};
      let x = num(lay.x, 0);
      const y = num(lay.y, 0);
      const widths = m.widths || [], heights = m.heights || [];
      const tiles = m.tiles || [];
      for (let i = 0; i < tiles.length; i++) {
        const w = num(widths[i], STAGE_W), hh = num(heights[i], STAGE_H);
        const tile = h('div', { class: 'tile' });
        tile.style.cssText = `left:${x}px;top:${y}px;width:${w}px;height:${hh}px`;
        const rel = relFromResource(tiles[i]);
        const got = await this.track(loadImage([api.assetUrl(rel)]));
        if (got) {
          const im = h('img', { src: got.url, alt: '', style: { width: '100%', height: '100%', objectFit: 'cover' } });
          tile.appendChild(im);
        }
        this.mosaicLayer.appendChild(tile);
        x += w;
      }
    }

    async addItem(m) {
      const rel = relFromResource(m && m.resource);
      if (!rel) return;
      const got = await this.track(loadImage([api.assetUrl(rel)]));
      if (!got) return;
      const key = m.key || rel;
      const old = this.items.get(key);
      if (old) old.remove();
      const img = got.img;
      const k = Math.min(1, STAGE_W / img.naturalWidth, STAGE_H / img.naturalHeight);
      const el = h('img', { src: got.url, alt: '' });
      el.style.left = num(m.x, 0) + 'px';
      el.style.top = num(m.y, 0) + 'px';
      el.style.width = img.naturalWidth * k + 'px';
      el.style.height = img.naturalHeight * k + 'px';
      el.style.zIndex = String(Math.round(num(m.layer, 5)));
      this.extraLayer.appendChild(el);
      this.items.set(key, el);
    }

    flash(m) {
      const lay = this.flashLayer;
      lay.style.transition = 'none';
      lay.style.opacity = String(num(m.opacity, 1));
      requestAnimationFrame(() => {
        lay.style.transition = `opacity ${Math.max(0.1, num(m.duration, 0.3))}s ease-out`;
        lay.style.opacity = '0';
      });
    }

    setBlocker(a) {
      this.blockLayer.style.opacity = String(clamp(num(a, 0), 0, 1));
    }

    shake() {
      const sb = this.shakeBox;
      sb.classList.remove('shake');
      void sb.offsetWidth;
      sb.classList.add('shake');
      setTimeout(() => sb.classList.remove('shake'), 480);
    }

    tween(m) {
      const dur = Math.max(0.08, num(m.duration, 1)) / this.speed;
      const from = m.from || {}, to = m.to || {};
      const tf = (o) => `translate(${num(o.x, 0)}px, ${num(o.y, 0)}px) scale(${num(o.xscale, 1)}, ${num(o.yscale, 1)})`;
      const cgOn = this.cgImg.some((im) => im.getAttribute('src') && im.style.opacity !== '0');
      const targets = cgOn ? this.cgImg : this.bgImg;
      for (const el of targets) {
        el.style.transition = 'none';
        el.style.transform = tf(from);
        void el.offsetWidth;
        el.style.transition = `transform ${dur}s linear`;
        el.style.transform = tf(to);
      }
    }

    music(m) {
      if (!m) return;
      // BGM 依赖镜像下来的 audio 资源；本地一份都没有就别去 CDN 白拉 404
      if (!(S.stats && S.stats.assets)) return;
      const rel = relFromResource(m.loop || m.intro || '');
      if (!rel) {
        if (this.musicEl) { try { this.musicEl.pause(); } catch { /* noop */ } this.musicEl = null; }
        return;
      }
      if (!this.musicEl) this.musicEl = new Audio();
      const vol = clamp(num(m.volume, 0.6), 0, 1) * 0.5;
      this.musicEl.volume = vol;
      if (this.musicEl.dataset.rel === rel) return;
      this.musicEl.dataset.rel = rel;
      this.musicEl.src = api.assetUrl(rel);
      this.musicEl.loop = true;
      this.musicEl.play().catch(() => { /* CDN 上没有音频就安静跳过 */ });
    }

    /* ---------- cue 分发 ---------- */
    async applyCue(line, instant) {
      const m = line.media || {};
      switch (m.type) {
        case 'background': return this.setBackground(m);
        case 'slot': return this.applySlot(m, instant);
        case 'actors': return this.applyActors(m, instant);
        case 'image':
        case 'illustration':
        case 'image-effect': return this.setCG(m);
        case 'cg-clear': return this.clearCG();
        case 'image-tween': return this.tween(m);
        case 'image-flash': return this.flash(m);
        case 'mosaic': return this.setMosaic(m);
        case 'mosaic-tween': return;
        case 'cg-item':
        case 'item': return this.addItem(m);
        case 'blur': return;
        case 'music': return this.music(m);
        case 'blocker': return this.setBlocker(m.a != null ? m.a : m.opacity);
        case 'curtain': return this.setBlocker(0);
        case 'camera-shake':
        case 'camerashake':
        case 'shake': return this.shake();
        default: return;
      }
    }

    async applySlot(m, instant) {
      const actors = Array.isArray(m.actors) ? m.actors : [];
      // focus 是「本次 charslot 命令」的属性，不是全局状态。
      // 若本 cue 没写 focus，以前几百行前的 focus 会一直挂到新进场角色身上
      // （表现为：单人场景里说话人莫名其妙是暗的）。没写就清掉。
      if (m.focus === undefined) this.focus = null;
      if (actors.length) {
        for (const a of actors) {
          const slot = a.slot != null ? a.slot : m.slot;
          if (slot == null) continue;
          await this.setActor(slot, a);
        }
      } else if (m.slot != null) {
        this.removeActor(m.slot, !instant);
      } else {
        this.clearActors(!instant);
      }
      if (m.focus !== undefined) this.applyFocus(m.focus);
    }

    async applyActors(m, instant) {
      const actors = Array.isArray(m.actors) ? m.actors : [];
      if (m.focus === undefined) this.focus = null;
      if (!actors.length) {
        this.clearActors(!instant);
      }
      for (const a of actors) {
        const slot = a.slot != null ? a.slot : (m.slot != null ? m.slot : 'center');
        await this.setActor(slot, a);
      }
      if (m.focus !== undefined) this.applyFocus(m.focus);
    }

    /* ---------- 文本 ---------- */
    showLine(line) {
      if (line.type === 'screen') return this.showScreen(line);
      if (line.type === 'choice') return this.showChoice(line);
      const text = pickText(line, this.lang) || pickText(line, 'zh');
      if (!text) return false;
      const spk = pickSpk(line, this.lang);
      this.dlgChoices.innerHTML = '';
      this.dlg.classList.remove('choices');
      this.dlg.classList.remove('hidden');
      this.dlg.classList.toggle('narr', !spk);
      this.dlgName.textContent = spk || '';
      // 名字越长字号越小（游戏常量 NAME_FONT_MAX=30 / MIN=25）。
      // 用 class 而不是内联 px，这样能跟着舞台缩放（cqw 变量）。
      const nl = spk ? [...spk].length : 0;
      this.dlgName.classList.toggle('sm', nl > 4 && nl <= 8);
      this.dlgName.classList.toggle('xs', nl > 8);
      this.waitingText = true;
      this.typeText(text);
      this.playVoice(line);
      return true;
    }

    showScreen(line) {
      const text = pickText(line, this.lang) || pickText(line, 'zh');
      if (!text) return false;
      this.playVoice(null);
      this.screenLayer.textContent = text;
      this.screenLayer.classList.add('show');
      this.dlg.classList.add('hidden');
      this.waitingText = true;
      this.typing = false;
      this.fullText = text;
      this.scheduleAuto();
      this.hud();
      return true;
    }

    showChoice(line) {
      const opts = line.options || [];
      if (!opts.length) return false;
      this.playVoice(null);
      this.dlg.classList.remove('hidden');
      this.dlg.classList.add('choices');
      this.dlg.classList.remove('narr');
      this.dlgChoices.innerHTML = '';
      for (const op of opts) {
        const t = pickText(op, this.lang) || pickText(op, 'zh');
        this.dlgChoices.appendChild(h('button', {
          class: 'dlg-choice',
          onclick: (ev) => { ev.stopPropagation(); this.next(); },
        }, t));
      }
      this.waitingText = true;
      this.typing = false;
      this.fullText = '';
      this.scheduleAuto();
      return true;
    }

    typeText(text) {
      clearInterval(this.typeTimer);
      this.fullText = text;
      this.typing = true;
      this.dlgText.textContent = '';
      const t0 = performance.now();
      const msPerChar = 24 / this.speed;
      let shown = 0;
      this.typeTimer = setInterval(() => {
        const n = Math.min(text.length, Math.floor((performance.now() - t0) / msPerChar));
        if (n === shown) return;
        shown = n;
        this.dlgText.textContent = text.slice(0, n);
        if (n >= text.length) this.endTyping();
      }, 16);
    }

    completeTyping() {
      clearInterval(this.typeTimer);
      this.dlgText.textContent = this.fullText || '';
      this.endTyping();
    }

    endTyping() {
      clearInterval(this.typeTimer);
      this.typing = false;
      this.hud();
      // 有配音（或正等它起播）时先别读秒，等 handleVoiceEnd 接
      if (this.auto && (this.voicePlaying || this.voicePending)) return;
      this.scheduleAuto();
    }

    scheduleAuto(extra, onlyGap) {
      clearTimeout(this.autoTimer);
      if (!this.auto) return;
      if (this.voicePlaying || this.voicePending) return;   // 配音还没播完，交给 handleVoiceEnd
      const len = (this.fullText || '').length;
      const hold = clamp(900 + len * 60, 1200, 8000) / this.speed;
      const wait = (extra || 0) + (onlyGap ? 0 : hold);
      this.autoTimer = setTimeout(() => {
        if (this.auto && this.waitingText) this.next();
      }, wait);
    }

    async next() {
      if (this.dead) return;
      if (this.waitingText) {
        if (this.typing) { this.completeTyping(); return; }
        this.waitingText = false;
        this.stopVoice();                 // 手动切句：上一句 pause + 归零
        this.screenLayer.classList.remove('show');
        this.dlg.classList.add('hidden');
        this.dlg.classList.remove('choices');
        this.dlgChoices.innerHTML = '';
        clearTimeout(this.autoTimer);
      }
      if (this.busy) return;
      this.busy = true;
      const gen = this.gen;
      try {
        while (this.idx < this.cues.length) {
          const line = this.cues[this.idx];
          if (line.type === 'media') {
            const m = line.media || {};
            this.sfx.triggerAt(this.idx);
            if (m.type === 'image-wait') {
              this.idx++;
              this.hud();
              if (this.auto) {
                await this.sleep(clamp(num(m.duration, 0.8) * 1000 / this.speed, 80, 8000));
                if (gen !== this.gen || this.dead) return;
              }
              continue;
            }
            await this.applyCue(line, false);
            if (gen !== this.gen || this.dead) return;
            this.idx++;
            this.hud();
            continue;
          }
          const shown = this.showLine(line);
          this.sfx.triggerAt(this.idx);
          this.idx++;
          this.hud();
          if (!shown) continue;
          break;
        }
        if (this.idx >= this.cues.length && !this.waitingText) {
          if (this.onEnd) this.onEnd();
        }
      } finally {
        this.busy = false;
      }
    }

    async prev() {
      let i = this.idx - 2;
      while (i >= 0 && this.cues[i].type === 'media') i--;
      await this.seek(Math.max(0, i));
    }

    async seek(i) {
      const gen = ++this.gen;
      this.clearTimers();
      this.typing = false;
      this.waitingText = false;
      this.busy = false;
      this.resetVisual();
      const target = clamp(i, 0, this.cues.length);
      if (target > 1) await this.prefetch(target);
      if (this.dead || gen !== this.gen) return;
      for (let k = 0; k < target; k++) {
        if (this.dead || gen !== this.gen) return;
        const line = this.cues[k];
        if (line.type === 'media') await this.applyCue(line, true);
      }
      if (this.dead || gen !== this.gen) return;
      this.stage.classList.remove('instant');
      this.instantMode = false;
      this.idx = target;
      this.hud();
      await this.next();
    }

    setAuto(v) { this.auto = !!v; if (!v) clearTimeout(this.autoTimer); else this.scheduleAuto(); }
  }

  /* ==========================================================
     11. 演出页
     ========================================================== */
  function mergeLines(baseLines, mediaLines) {
    const base = new Map();
    for (const l of baseLines || []) base.set(l.id, l);
    const out = [];
    for (const m of mediaLines || []) {
      const b = base.get(m.id) || {};
      const row = { ...b };
      for (const [k, v] of Object.entries(m)) {
        if (v === null || v === undefined) continue;
        if (typeof v === 'string' && v === '' && b[k]) continue;   // 别用空串盖掉正文
        row[k] = v;
      }
      for (const lg of ['zh', 'tw', 'en', 'ja', 'ko']) {
        const k = 'spk_' + lg;
        if (b[k]) row[k] = b[k];
      }
      out.push(row);
    }
    return out;
  }

  async function viewPlay(id, startCue) {
    const entry = S.byId.get(id) || { id, title: id, chapter: '', category: '', tag: '', seq: 0, total: 1 };
    const page = h('div', { class: 'stage-page' });
    const hold = h('div', { class: 'stage-hold' });

    const btnPrev = h('button', { class: 'sb-btn', title: '上一句', onclick: () => P.prev() }, '上一句');
    const btnNext = h('button', { class: 'sb-btn', title: '下一句', onclick: () => P.next() }, '下一句');
    const btnReplay = h('button', { class: 'sb-btn', onclick: () => P.seek(0) }, '重播');
    const btnAuto = h('button', { class: 'sb-btn', onclick: () => { P.setAuto(!P.auto); syncAuto(); } }, '自动');
    const btnVoice = h('button', {
      class: 'sb-btn is-on',
      title: '逐句配音开关',
      onclick: () => {
        P.setVoiceOn(!P.voiceOn);
        btnVoice.classList.toggle('is-on', P.voiceOn);
        btnVoice.textContent = P.voiceOn ? '配音' : '配音关';
      },
    }, '配音');
    const btnSfx = h('button', {
      class: 'sb-btn is-on',
      title: '音效开关',
      onclick: () => {
        P.setSfxOn(!P.sfxOn);
        btnSfx.classList.toggle('is-on', P.sfxOn);
        btnSfx.textContent = P.sfxOn ? '音效' : '音效关';
      },
    }, '音效');
    const btnSub = h('button', {
      class: 'sb-btn is-on',
      onclick: () => { P.dlg.classList.toggle('hidden'); btnSub.classList.toggle('is-on'); },
    }, '字幕');
    const btnRead = h('button', { class: 'sb-btn', title: '查看文本', onclick: () => go('#/read/' + encodeURIComponent(id)) }, '文本');

    const fill = h('i');
    const track = h('div', {
      class: 'sb-track',
      title: '拖动定位',
      onclick: (e) => {
        const r = e.currentTarget.getBoundingClientRect();
        P.seek(Math.round(clamp((e.clientX - r.left) / r.width, 0, 1) * P.cues.length));
      },
    }, fill);
    const posEl = h('span', { id: 'stPos', class: 'sb-pos' }, '000 / 000');
    const voiceEl = h('span', { id: 'stVoice', class: 'sb-voice' }, '');

    // 控件全部在舞台下方的控制条里，画面里不放任何按钮
    const bar = h('div', { class: 'stage-bar' },
      h('div', { class: 'sb-group sb-left' },
        h('button', { class: 'sb-back', onclick: () => go('#/') }, '‹ 目录'),
        h('span', { class: 'sb-title' },
          `${entry.category} · ${entry.chapter} / ${entry.title}${entry.tag ? ' · ' + entry.tag : ''}`)),
      h('div', { class: 'sb-group sb-mid' },
        btnPrev, btnNext, btnReplay, btnAuto, btnVoice, btnSfx, btnSub, btnRead),
      h('div', { class: 'sb-group sb-right' }, voiceEl, posEl),
      track);

    page.append(hold, bar);

    viewEl.innerHTML = '';
    viewEl.appendChild(page);
    document.body.classList.add('view-play');
    document.title = `${entry.title} · 演出 · 泰拉故事`;

    const P = new StagePlayer(hold);
    P.lang = S.lang;
    S.player = P;

    let idleTimer = null;
    const bumpIdle = () => {
      page.classList.remove('idle');
      clearTimeout(idleTimer);
      idleTimer = setTimeout(() => { if (P.auto) page.classList.add('idle'); }, 2600);
    };
    page.addEventListener('mousemove', bumpIdle);
    bumpIdle();

    function syncAuto() {
      btnAuto.classList.toggle('is-on', P.auto);
      btnVoice.classList.toggle('is-on', P.voiceOn);
      btnSfx.classList.toggle('is-on', P.sfxOn);
      bumpIdle();
    }
    P.sfx.onChange = () => bumpIdle();
    P.onHud = ({ idx, total }) => {
      const pos = $('#stPos');
      if (pos) pos.textContent = `${String(idx).padStart(3, '0')} / ${String(total).padStart(3, '0')}`;
      fill.style.width = `${(idx / Math.max(1, total)) * 100}%`;
      // 记住演出的位置（连播时时也能续上）
      if (!P.saveTimer) {
        P.saveTimer = setTimeout(() => {
          P.saveTimer = null;
          api.progressSet(id, { cue: Math.max(0, P.idx - 1), mode: 'play' });
        }, 900);
      }
    };

    // 控制条右侧：当前句说话人 + 配音情况（画面里不放这些角标）
    P.onVoice = ({ on, playing, pending, item, speaker }) => {
      const el = $('#stVoice');
      if (!el) return;
      if (!item && !speaker) { el.textContent = '配音待命'; return; }
      const name = (item && item.speaker) || speaker || '旁白';
      let label;
      if (!on) label = '配音已关闭';
      else if (!item) label = '无配音';
      else if (playing) label = `配音 ${num(item.dur, 0).toFixed(1)}s`;
      else label = pending ? '配音起播…' : '配音就绪';
      el.innerHTML = '';
      el.append(h('b', {}, name), h('span', {}, ' · ' + label));
    };
    P.emitVoice();
    P.onEnd = () => {
      // 只在状态栏标一下，不弹 toast：截图/跳转时容易误触
      const pos = $('#stPos');
      if (pos && !/完$/.test(pos.textContent)) pos.textContent += ' · 完';
    };

    // 点击推进
    P.frame.addEventListener('click', () => { P.next(); bumpIdle(); });

    // 键盘
    const onKey = (e) => {
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'SELECT')) return;
      if (e.key === ' ') { e.preventDefault(); P.next(); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); P.next(); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); P.prev(); }
      else if (e.key === 'a' || e.key === 'A') { P.setAuto(!P.auto); syncAuto(); }
      else if (e.key === 'Escape') { e.preventDefault(); go('#/'); }
    };
    document.addEventListener('keydown', onKey);
    const oldDestroy = P.destroy.bind(P);
    P.destroy = () => { oldDestroy(); document.removeEventListener('keydown', onKey); clearTimeout(idleTimer); };

    // 立绘定位表（只拉一次）
    if (!S.locatorPromise) S.locatorPromise = api.locator().then((r) => (r && r.data) || {}).catch(() => ({}));
    S.locator = await S.locatorPromise;
    P.locator = S.locator;

    const [scene, media, sfxRes] = await Promise.all([
      api.scene(id),
      api.media(id),
      api.caps.sfx ? api.sfx(id).catch(() => ({ cues: [] })) : Promise.resolve({ cues: [] }),
    ]);
    if (!media || !media.available || !media.lines || !media.lines.length) {
      P.load([]);
      hold.innerHTML = '';
      hold.appendChild(h('div', { class: 'stage-note' },
        '这一章没有可用的演出数据。',
        h('br'),
        h('span', { style: { color: 'rgba(233,231,226,.36)' } },
          S.api.caps.media ? 'data/library/media 下没有对应文件' : '当前运行方式没有演出数据：请用 Electron（npm start）或 npm run dev')));
      return 'play';
    }
    const lines = mergeLines(scene && scene.lines ? scene.lines : [], media.lines);
    P.load(lines);
    // 逐句配音：data/audio/<sceneId>/index.json 的 items[].key 就是 line id
    const audioItems = (scene && scene.audio && scene.audio.items) || [];
    const voiceMap = new Map();
    for (const it of audioItems) if (it && it.key) voiceMap.set(it.key, it);
    P.setVoice(voiceMap, id);
    P.setSfx((sfxRes && sfxRes.cues) || []);
    let startFrom = 0;
    if (startCue != null) {
      startFrom = Math.max(0, startCue);
    } else {
      try {
        const saved = await api.progressGet(id);
        if (saved && saved.mode === 'play' && Number.isFinite(saved.cue)) startFrom = Math.max(0, saved.cue);
      } catch { /* 进度不可用就从 0 开始 */ }
    }
    await P.seek(startFrom);
    syncAuto();
    return 'play';
  }

  /* ==========================================================
     12. 截图钩子（desktop/main.js --shoot 用）
     ========================================================== */
  window.__tsShoot = async (spec) => {
    const wait = (ms) => sleep(ms);
    try {
      if (spec.kind === 'catalog') {
        go('#/');
        await wait(120);
        await S.viewReady;
        window.scrollTo(0, 0);
        await wait(500);
        return 'ok';
      }
      if (spec.kind === 'catalog-sections') {
        if (location.hash !== '#/' && location.hash !== '') go('#/');
        await wait(140);
        await S.viewReady;
        const sec = document.getElementById(spec.target || 'cat-0');
        if (sec) {
          const y = sec.getBoundingClientRect().top + window.scrollY - 90;
          window.scrollTo(0, y);
        }
        await wait(600);
        return 'ok';
      }
      if (spec.kind === 'reader') {
        const q = [];
        if (spec.dual) q.push('dual=' + encodeURIComponent(spec.dual));
        if (spec.line != null) q.push('line=' + spec.line);
        go('#/read/' + spec.id + (q.length ? '?' + q.join('&') : ''));
        await wait(140);
        await S.viewReady;
        await wait(320);
        window.scrollTo(0, 0);
        await wait(160);
        return 'ok';
      }
      if (spec.kind === 'stage') {
        if (location.hash !== '#/play/' + spec.id) go('#/play/' + spec.id);
        await wait(120);
        await S.viewReady;
        const P = S.player;
        if (!P) return 'no-player';
        await P.seek(spec.cue || 0);
        await P.settle();
        return 'ok';
      }
      return 'unknown-kind';
    } catch (e) {
      console.error('[shoot]', e);
      return 'error: ' + (e && e.message ? e.message : e);
    }
  };

  /* ==========================================================
     13. 自测钩子（--autotest / 控制台排查用）
     ========================================================== */
  window.__tsDebug = () => {
    const P = S.player;
    const base = { view: S.view, api: S.mode, lang: S.lang };
    if (!P) return base;
    return {
      ...base,
      idx: P.idx,
      total: P.cues.length,
      auto: P.auto,
      voiceOn: P.voiceOn,
      voice: P.voicePlaying ? 'playing' : P.voicePending ? 'pending' : 'idle',
      speaker: P.voiceItem ? P.voiceItem.speaker : null,
      file: P.voiceItem ? P.voiceItem.file : null,
      log: P.voiceLog.slice(-10),
      sfx: P.sfx.snapshot(),
    };
  };

  /** 自动连播一段，采样"推进到第几句 / 配音是否跟得上 / 有没有卡住" */
  window.__tsAutotest = async (spec) => {
    spec = spec || {};
    const id = spec.id || 'ak_activities_act53side_level_act53side_08_end';
    const seconds = spec.seconds || 60;
    go('#/play/' + id + '?cue=' + (spec.cue || 0));
    await sleep(140);
    await S.viewReady;
    const P = S.player;
    if (!P) return { error: 'no player' };
    P.setAuto(true);
    const t0 = Date.now();
    const samples = [];
    let lastIdx = -1, stalls = 0, maxStalls = 0;
    while (Date.now() - t0 < seconds * 1000) {
      await sleep(2500);
      const t = Math.round((Date.now() - t0) / 1000);
      const voice = P.voicePlaying ? 'playing' : P.voicePending ? 'pending' : 'idle';
      samples.push({
        t, idx: P.idx, voice,
        speaker: P.voiceItem ? P.voiceItem.speaker : null,
        text: (P.fullText || '').slice(0, 16),
        sfx: P.sfx.active.size,
        ch: [...P.sfx.active.keys()].join('/'),
      });
      if (P.idx === lastIdx) { stalls++; maxStalls = Math.max(maxStalls, stalls); }
      else { lastIdx = P.idx; stalls = 0; }
      if (samples.length % 4 === 0) console.log('[autotest] sample', JSON.stringify(samples[samples.length - 1]));
      if (P.idx >= P.cues.length) break;
    }
    const played = P.voiceLog.filter((x) => x.state === 'play').length;
    return {
      id,
      total: P.cues.length,
      idx: P.idx,
      finished: P.idx >= P.cues.length,
      seconds: Math.round((Date.now() - t0) / 1000),
      voicePlays: played,
      voiceMissing: P.voiceLog.filter((x) => x.state === 'none').length,
      maxStallSamples: maxStalls,
      sfx: {
        plays: P.sfx.stats.play,
        stops: P.sfx.stats.stop,
        missing: P.sfx.stats.missing,
        active: [...P.sfx.active.keys()],
        tail: P.sfx.log.slice(-10),
      },
      // 三层音频是否同时在跑（voice / music / sfx 各自独立元素）
      audioLayers: {
        voice: P.voiceEl ? !P.voiceEl.paused : false,
        music: P.musicEl ? !P.musicEl.paused : null,
        musicVol: P.musicEl ? +P.musicEl.volume.toFixed(2) : null,
        musicSrc: P.musicEl ? (P.musicEl.currentSrc || '').split('/').pop() : null,
        sfxChannels: [...P.sfx.active.keys()],
      },
      samples,
      tail: P.voiceLog.slice(-6),
    };
  };

  /* ==========================================================
     14. 走起
     ========================================================== */
  boot();
})();
