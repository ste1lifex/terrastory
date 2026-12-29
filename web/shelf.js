/* 泰拉故事 · 本地剧情库。封面按需读取，只有打开专题子页时才汇总整部活动。 */
'use strict';
window.createStoryShelf = function createStoryShelf(ctx) {
  const { S, api, apiUrl, h, go, toast, fmt, pad2, openStage, dubLabel, download, pickText, pickSpk,
    readerLines, readThrough, cleanInline, relFromResource, viewEl } = ctx;
  const order = new Map(S.entries.map((entry, i) => [entry.id, i]));
  const books = S.tree.flatMap(cat => cat.groups.map(g => ({
    ...g, category: cat.title, key: g.chapters[0].id, en: g.chapters[0].chapterEn,
    publishedAt: Math.max(0, ...g.chapters.map(e => Number(e.publishedAt) || 0)),
    order: g.chapters[0].catalogOrder ?? order.get(g.chapters[0].id),
    voiced: g.chapters.filter(e => e.hasAudio),
    get playable() { return this.chapters.filter(e => e.hasMedia); },
  })));
  const index = new Map();
  for (const book of books) for (const e of book.chapters) index.set(e.id, book);
  const href = b => '#/story/' + encodeURIComponent(b.chapters[0].id);
  const read = (e, q = '') => '#/read/' + encodeURIComponent(e.id) + q;
  const review = (e, line) => read(e, '?line=' + line + '&review=1');
  const gen = e => '#/gen/' + encodeURIComponent(e.id);
  const recent = b => b.chapters.reduce((a, e) =>
    (S.progress.scenes[e.id]?.at || 0) > (S.progress.scenes[a?.id]?.at || 0) ? e : a, null);
  const bookFirstLocal = b => b.chapters.find(e => e.hasScene !== false);
  const track = b => recent(b) || bookFirstLocal(b) || b.chapters[0];
  // 回顾表给出国服剧情开放时间。新条目可能先到达目录，沿用该目录的收录位置，避免伪造日期。
  const releases = books.filter(b => ['活动剧情', '故事集'].includes(b.category));
  if (!releases.length) releases.push(...books);
  releases.sort((a, b) => a.order - b.order);
  let previous = 0;
  for (const b of releases) {
    if (b.publishedAt) previous = b.publishedAt;
    b.releaseOrder = previous;
  }
  releases.sort((a, b) => b.releaseOrder - a.releaseOrder || b.order - a.order);
  const date = b => b.publishedAt > 0
    ? new Date((b.publishedAt + 8 * 3600) * 1000).toISOString().slice(0, 10) : '';
  const saved = new Set();
  try {
    for (const id of JSON.parse(localStorage.getItem('ts.books') || '[]')) if (index.has(id)) saved.add(id);
  } catch { /* 隐私模式保留会话内收藏 */ }
  const covers = new Map();
  const state = { filter: '', tab: '', offset: 0, y: 0 };
  const paths = {
    play: 'M7 4L20 12L7 20Z', pause: 'M8 5V19 M16 5V19',
    back: 'M15 5L8 12L15 19', next: 'M9 5L16 12L9 19',
    bookmark: 'M6 4H18V21L12 17L6 21Z',
    book: 'M12 6Q6 3 2 5V19Q6 17 12 20Q18 17 22 19V5Q18 3 12 6V20',
    sound: 'M3 10V14 M7.5 6V18 M12 2V22 M16.5 8V16 M21 5V19',
    search: 'M17 10A7 7 0 1 1 3 10A7 7 0 0 1 17 10 M15 15L21 21',
    stage: 'M3 4H21V18H3Z M9 21H15 M10 8L15 11L10 14Z',
  };
  const icon = key => h('span', { class: 'ss-icon', 'aria-hidden': 'true',
    html: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' + paths[key] + '"/></svg>' });
  const btn = (text, fn, symbol, cls = '') => h('button', {
    class: 'ss-btn ' + cls, title: text, 'aria-label': text, onclick: fn,
  }, symbol && icon(symbol), cls.includes('icon-only') ? null : text);
  const openBook = b => go(href(b));
  const subtitle = e => [e.tag, e.title].filter(Boolean).join('　');
  const text = s => cleanInline(s).replace(/\\n/g, ' ').trim();
  const file = rel => S.mode === 'electron' ? 'tstory://local/' + rel : api.assetUrl(rel) + '?local=1';

  // 只允许镜像中的图和音乐。缺图时绘制离线风景，不向 CDN 请求。
  function asset(resource) {
    const path = relFromResource(resource);
    const hit = /^assets\/avg\/(images|backgrounds)\/([\w.-]+\.(?:jpg|png|webp))$/i.exec(path);
    if (hit) return file('assets/' + (hit[1] === 'images' ? 'images' : 'background') + '/' + hit[2]);
    if (/^assets\/audio\/(?:sound_beta_2\/)?music\/[\w/-]+\.mp3$/i.test(path))
      return file(path.replace('sound_beta_2/', ''));
    return '';
  }
  async function media(e) {
    if (!e?.hasMedia || !api.caps.assets) return [];
    try { return (await api.media(e.id)).lines || []; } catch { return []; }
  }
  // 剧本的画面/配乐指令位于台词前。按正文 ID 对齐，未对齐的素材只在显示全部时展示。
  function alignedMedia(lines, body) {
    const positions = new Map(body.flatMap((l, i) => l.id == null ? [] : [[String(l.id), i]]));
    let next;
    const cues = [];
    for (let i = lines.length - 1; i >= 0; i--) {
      const row = lines[i];
      if (row.type !== 'media' && row.id != null) next = positions.get(String(row.id));
      if (row.media) cues.push({ media: row.media, line: next });
    }
    return cues.reverse();
  }
  function cover(book) {
    const first = book.playable.find(e => readThrough(e.id) >= 0) || book.playable[0];
    const through = first ? readThrough(first.id) : -1;
    const key = first?.id + ':' + through;
    if (!covers.has(key)) covers.set(key, (async () => {
      const lines = await media(first);
      const body = through >= 0 ? readerLines(await api.scene(first.id, true).catch(() => null)) : [];
      const candidates = [], backs = [];
      for (const {media: m, line} of alignedMedia(lines, body)) {
        // 未读故事只取开场背景作封面，避免提前展示剧情插画或引文。
        if (!(line <= through) && (m.type !== 'background' || backs.length)) continue;
        if (['image', 'illustration', 'background'].includes(m.type)) {
          const url = asset(m.resource);
          if (url && !/\/(?:bg_)?(?:black|white|empty|transparent)\./i.test(url))
            (m.type === 'background' ? backs : candidates).push(url);
        }
      }
      return [...new Set(candidates.concat(backs))].slice(0, 4);
    })());
    return covers.get(key);
  }
  function art(b) {
    const box = h('div', { class: 'ss-art', 'aria-hidden': 'true', html: window.storyLandscape(b) });
    if (!b.playable.length) return box;
    cover(b).then(images => {
      if (!box.isConnected) return;
      const img = new Image();
      img.alt = '';
      let i = 0;
      img.onload = () => { if (box.isConnected) box.replaceChildren(img); };
      img.onerror = () => { if (box.isConnected && images[i]) img.src = images[i++]; };
      if (images.length) img.src = images[i++];
    });
    return box;
  }

  let sound;
  function stop() {
    if (!sound) return;
    sound.pause(); sound.reset(); sound = null;
  }
  function sample(title, url, label = '试听') {
    const bar = h('i'), button = btn(label, () => {
      if (sound?.button === button) { stop(); return; }
      stop();
      const el = new Audio();
      el.button = button;
      sound = el;
      el.reset = () => {
        button.classList.remove('running');
        button.replaceChildren(icon('play'), label, bar);
        button.setAttribute('aria-label', label + ' ' + title);
        bar.style.width = '0';
      };
      button.classList.add('running');
      button.setAttribute('aria-label', '停止播放 ' + title);
      button.replaceChildren(icon('pause'), '停止', bar);
      el.ontimeupdate = () => { if (el === sound && el.duration) bar.style.width = (el.currentTime / el.duration * 100) + '%'; };
      el.onended = () => { if (el === sound) stop(); };
      el.onerror = () => { if (el === sound) { stop(); toast('本地音频不可用，请检查素材或配音'); } };
      el.src = url;
      el.play().catch(el.onerror);
    }, 'play', 'ss-sample');
    button.append(bar);
    button.title = title;
    button.setAttribute('aria-label', label + ' ' + title);
    return button;
  }
  function saveButton(b, compact = false) {
    const button = btn('收藏', () => {
      if (saved.has(b.key)) saved.delete(b.key); else saved.add(b.key);
      try { localStorage.setItem('ts.books', JSON.stringify([...saved])); }
      catch { toast('收藏仅在本次会话保留'); }
      update();
    }, 'bookmark', compact ? 'icon-only' : '');
    function update() {
      const on = saved.has(b.key);
      button.setAttribute('aria-pressed', String(on));
      button.title = on ? '取消收藏' : '收藏故事';
      button.setAttribute('aria-label', button.title);
      if (!compact) button.replaceChildren(icon('bookmark'), on ? '已收藏' : '收藏');
    }
    update();
    return button;
  }
  const progress = e => {
    const p = S.progress.scenes[e.id];
    return p && Number.isFinite(p.line) ? '第 ' + (p.line + 1) + ' 句' : '';
  };
  function banner(b, detail, stageShortcut, fromStage = false) {
    const e = track(b), resume = !!recent(b) && e.hasScene !== false, voiced = b.voiced.length;
    const quote = h('p', { class: 'ss-quote' }, subtitle(e));
    const missing = S.canDownload && !e.hasScene;
    const left = S.canDownload ? b.chapters.filter(ch => !ch.hasScene).length : 0;
    const target = !missing && e.hasAudio ? e : null;
    const info = [b.category, b.chapters.length + ' 章', left ? '已下载 ' + (b.chapters.length - left) + ' 章' : voiced ? voiced + ' 章有配音' : '本地阅读'];
    const actions = h('div', { class: 'ss-actions' });
    if (target) actions.append(btn(resume ? '继续收听' : '收听配音', () => go(read(target, '?listen=1')), 'play', 'primary'));
    if (missing) actions.append(btn(e === b.chapters[0] ? '下载首章并阅读' : '下载本章并阅读', () => download('chapter', e), 'book', 'primary'));
    else if (!target || detail) actions.append(btn(resume ? '继续阅读' : '开始阅读', () => go(read(e)), 'book', target ? '' : 'primary'));
    if (stageShortcut) actions.append(stageShortcut);
    if (detail && resume) actions.append(btn('从头阅读', () => go(read(b.chapters[0], '?line=0'))));
    if (left && b.chapters.length > 1) actions.append(btn('下载整部正文', () => download('book', e), 'next'));
    else if (!S.textOnly && !target && e.hasScene !== false && S.mode !== 'dev-server')
      actions.append(btn('本地配音', () => go(gen(e)), 'sound'));
    if (!detail) actions.append(btn('故事详情', () => openBook(b), 'next'));
    if (detail) actions.append(saveButton(b));
    const label = h('div', { class: 'ss-label' }, icon('book'), date(b) || (resume ? '上次读到' : '剧情库'),
      h('i'), info.join('　·　'));
    return h('section', { class: 'ss-banner', dataset: { publishedAt: b.publishedAt } }, art(b),
      h('div', { class: 'ss-width ss-banner-in' },
        detail && h('a', { class: 'ss-back', href: fromStage ? '#/play' : '#/' }, icon('back'), fromStage ? '返回演出' : '返回剧情库'),
        label, h('h1', {}, b.title), b.en && b.en !== b.title && h('div', { class: 'ss-en' }, b.en),
        resume ? h('p', { class: 'ss-quote' }, [subtitle(e), progress(e)].filter(Boolean).join('　·　')) : quote,
        actions));
  }
  const byTime = b => S.progress.scenes[recent(b)?.id]?.at || 0;
  function home(filter) {
    const snapshot = window.history.state?.shelf;
    state.filter = snapshot?.filter || '';
    state.tab = snapshot?.tab || '最近更新';
    state.offset = snapshot?.offset || 0;
    state.featured = snapshot?.featured || 0;
    function remember() {
      const { filter, tab, offset, featured } = state;
      window.tsNavigation.remember({ shelf: { filter, tab, offset, featured } });
    }
    const history = books.filter(recent).sort((a, b) => byTime(b) - byTime(a));
    const voiced = books.filter(b => b.voiced.length).sort((a, b) => b.voiced.length - a.voiced.length);
    const picks = releases.slice(0, 12);
    const head = h('div', { class: 'ss-head' });
    const deck = h('div', { class: 'ss-cards' });
    const tabs = h('div', { class: 'ss-tabs' });
    const rail = h('section', { class: 'ss-width ss-strip' });
    const search = h('input', {
      id: 'q', type: 'search', autocomplete: 'off', placeholder: '筛选故事、章节或关卡编号',
      value: state.filter, oninput: ev => { state.filter = ev.target.value; remember(); filter(state.filter.trim()); },
    });
    const toolbar = h('div', { class: 'ss-width ss-catalog' },
      h('h2', {}, '全部剧情'),
      h('label', { class: 'ss-query' }, icon('search'), search, h('small', { id: 'scount' })),
      h('a', { class: 'ss-find', href: 'search.html' }, '全站搜索', icon('next')));
    const empty = h('p', { id: 'shelfEmpty', hidden: true, class: 'ss-empty' }, '没有匹配章节，试试其他名称或关卡编号。');
    viewEl.append(head, rail, toolbar, empty);
    if (!picks.length) { state.apply = null; return; }
    const sources = {
      '最近更新': releases,
      '最近阅读': history, '本地配音': voiced, '我的收藏': [],
    };
    if (!Object.hasOwn(sources, state.tab)) state.tab = '最近更新';
    const prev = btn('上一组', () => { state.offset -= size(); render(); }, 'back', 'icon-only');
    const next = btn('下一组', () => { state.offset += size(); render(); }, 'next', 'icon-only');
    const size = () => innerWidth < 740 ? 2 : innerWidth < 1050 ? 3 : 4;
    const picker = h('div', { class: 'ss-switch' });
    function show(i) {
      state.featured = (i + picks.length) % picks.length;
      head.replaceChildren(banner(picks[state.featured], false), picker);
      const change = i => { show(i); render(); };
      picker.replaceChildren(btn('上一个故事', () => change(state.featured - 1), 'back', 'icon-only'),
        h('span', {}, pad2(state.featured + 1) + ' / ' + fmt(picks.length)),
        btn('下一个故事', () => change(state.featured + 1), 'next', 'icon-only'));
      picker.hidden = picks.length < 2;
    }
    function render() {
      sources['我的收藏'] = [...saved].reverse().map(key => index.get(key));
      const entries = sources[state.tab].filter(b => state.tab !== '最近更新' || b !== picks[state.featured] || releases.length === 1);
      for (const tab of tabs.children) tab.setAttribute('aria-pressed', String(tab.textContent === state.tab));
      const n = size();
      state.offset = Math.min(Math.max(0, state.offset), Math.max(0, Math.floor((entries.length - 1) / n) * n));
      remember();
      prev.disabled = state.offset === 0;
      next.disabled = state.offset + n >= entries.length;
      deck.replaceChildren(...entries.slice(state.offset, state.offset + n).map(b => storyCard(b, state.tab)));
      if (!entries.length) deck.append(h('div', { class: 'ss-empty' }, ({
        '最近阅读': '打开任意章节后，可以从这里继续。',
        '本地配音': '在故事详情里选择章节，生成的配音会出现在这里。',
        '我的收藏': '在故事详情页点「收藏」，把喜欢的故事留在这里。',
      })[state.tab] || '从下方目录选择章节。'));
    }
    for (const name of Object.keys(sources)) tabs.append(btn(name, () => { state.tab = name; state.offset = 0; render(); }));
    rail.append(h('div', { class: 'ss-between' }, tabs, h('div', { class: 'ss-pager' }, prev, next)), deck);
    show(state.featured || 0);
    render();
    let cols = size();
    const resize = () => { if (cols !== size()) { cols = size(); render(); } };
    window.addEventListener('resize', resize);
    S.disposeView = () => {
      state.y = location.hash.startsWith('#/story/') ? window.scrollY : 0;
      window.removeEventListener('resize', resize);
      state.apply = null;
    };
    search.addEventListener('keydown', ev => {
      if (ev.key === 'Enter') document.querySelector('.cat:not([style*="display: none"])')?.scrollIntoView();
    });
    state.apply = () => {
      if (state.filter) filter(state.filter.trim());
      if (state.y) window.scrollTo(0, state.y);
      state.y = 0;
    };
  }
  function storyCard(b, tab, fromStage = false) {
    const e = recent(b);
    const info = tab === '最近更新' ? [date(b), b.category, b.chapters.length + ' 章']
      : e ? [e.tag || e.title, progress(e)] : [b.category, b.chapters.length + ' 章'];
    return h('a', { class: 'ss-card', href: href(b) + (fromStage ? '?from=play' : ''),
      dataset: { publishedAt: b.publishedAt } },
      h('div', { class: 'ss-cover' }, art(b), b.voiced.length > 0 && h('span', {}, icon('sound'), '有配音')),
      h('strong', {}, b.title),
      h('small', {}, info.filter(Boolean).join(' · ')));
  }

  // 演出和目录共用题图、按钮与章节卡片。未下载时直接选章，无需先准备全库。
  function playList(media, filter) {
    const timeline = media.slice().sort((a, b) =>
      (S.progress.scenes[b.id]?.at || 0) - (S.progress.scenes[a.id]?.at || 0) ||
      (index.get(b.id).publishedAt - index.get(a.id).publishedAt));
    const first = timeline[0];
    const book = first ? index.get(first.id) : releases[0];
    if (!book) {
      viewEl.append(h('div', { class: 'ss-empty' }, '暂无剧情，先在下载管理获取目录。'));
      return;
    }
    const scene = first || book.chapters[0];
    const actions = h('div', { class: 'ss-actions' });
    if (first) actions.append(btn('观看演出', () => openStage(first.id), 'play', 'primary'));
    else if (S.canDownload) actions.append(btn('下载首章演出', () => download('stage', scene), 'stage', 'primary'));
    actions.append(btn('选择章节', () => go(href(book) + '?from=play'), 'book'));
    const info = first ? [book.category, book.playable.length + ' 章可看', first.hasAudio ? dubLabel(first) : '原声音乐与音效']
      : [book.category, book.chapters.length + ' 章', date(book)];
    viewEl.append(h('section', { class: 'ss-banner ss-stage-hero' + (first ? ' has-local' : '') }, art(book),
      h('div', { class: 'ss-width ss-banner-in' },
        h('div', { class: 'ss-label' }, icon('stage'), first ? '本地演出' : '演出', h('i'), info.filter(Boolean).join('　·　')),
        h('h1', {}, book.title), book.en && book.en !== book.title && h('div', { class: 'ss-en' }, book.en),
        h('p', { class: 'ss-quote' }, subtitle(scene)), actions)));
    if (!first) {
      const alt = releases.filter(b => b !== book);
      const message = S.canDownload ? '还没有下载演出。选一章保存正文、画面和音乐，之后就能离线观看。'
        : '还没有本地演出。下载演出素材后，即可在这里观看。';
      const suggest = h('section', { class: 'ss-width ss-suggest' },
        h('div', { class: 'ss-between cat-empty' }, h('p', {}, message),
          S.mode !== 'dev-server' && h('a', { class: 'ss-find', href: 'setup.html?plan=core' }, '批量下载', icon('next'))));
      if (alt.length) {
        const deck = h('div', { class: 'ss-cards' });
        const resize = () => deck.replaceChildren(...alt.slice(0, innerWidth < 740 ? 2 : innerWidth < 1050 ? 3 : 4)
          .map(b => storyCard(b, '最近更新', true)));
        suggest.append(h('div', { class: 'ss-between' }, h('h2', {}, '更多故事'),
          h('a', { class: 'ss-find', href: '#/' }, '全部剧情', icon('next'))), deck);
        resize();
        window.addEventListener('resize', resize);
        S.disposeView = () => window.removeEventListener('resize', resize);
      }
      viewEl.append(suggest);
      return;
    }
    const query = h('input', { id: 'plq', type: 'search', autocomplete: 'off',
      placeholder: '筛选演出、章节或关卡编号', 'aria-label': '筛选本地演出',
      value: history.state?.playFilter || '',
      oninput: () => {
        window.tsNavigation.remember({ playFilter: query.value });
        filter(query.value.trim());
      } });
    viewEl.append(h('div', { class: 'ss-width ss-catalog' },
      h('h2', {}, '已下载演出'),
      h('label', { class: 'ss-query' }, icon('search'), query, h('small', { id: 'plcount' }, fmt(media.length) + ' 章')),
      h('a', { class: 'ss-find', href: '#/' }, '选择更多故事', icon('next'))),
    h('p', { class: 'ss-empty', id: 'plEmpty', hidden: true, role: 'status' }, '本地没有匹配的演出，试试章节名或关卡编号。'));
  }

  function detail(id, fromStage) {
    const b = index.get(id);
    if (!b) return false;
    document.title = b.title + ' · 泰拉故事';
    const selected = track(b), rows = b.chapters;
    const tabs = h('nav', { class: 'ss-tabs', 'aria-label': '故事内容' });
    const panel = h('div', { class: 'ss-panel' });
    const strip = h('div', { class: 'ss-track', 'aria-label': '章节进度' });
    const wrap = h('div', { class: 'ss-width ss-details' });
    const known = b.voiced.reduce((n, e) => n + (e.audioStatus?.count || 0), 0);
    const metrics = h('div', { class: 'ss-between ss-note' },
      h('span', {}, '已打开 ', h('b', {}, rows.filter(e => recentLine(e)).length), ' / ' + rows.length + ' 章'),
      h('span', {}, icon('sound'), known ? '本机已有 ' + fmt(known) + ' 句配音' : S.canDownload && rows.some(e => !e.hasScene)
        ? '已保存 ' + rows.filter(e => e.hasScene).length + ' / ' + rows.length + ' 章正文'
        : S.textOnly ? '正文已保存在本机' : '可在本机逐章配音'));
    function recentLine(e) { return readThrough(e.id) >= 0; }
    let generation = 0;
    let activeTab, showAll = false;
    const range = h('div', { class: 'ss-range' }, h('span', {}, '防剧透'),
      ...['只看已读', '显示全部'].map((label, i) => btn(label, () => {
        if (showAll === !!i) return;
        showAll = !!i;
        choose(activeTab);
      })));
    const artDialog = h('dialog', { class: 'ss-dialog' });
    artDialog.onclick = ev => { if (ev.target === artDialog) artDialog.close(); };
    const quotes = h('dialog', { class: 'ss-dialog ss-quotes', 'aria-labelledby': 'ssActorTitle', onclose: stop });
    function locate(i, stage = false) {
      if (activeTab !== '章节') choose('章节');
      const row = panel.children[i];
      row?.scrollIntoView({ block: 'center', behavior: stage ? 'instant' : 'smooth' });
      (stage ? row?.querySelector('.ss-open-stage') : row)?.focus({ preventScroll: true });
    }
    // 不替用户播放另一章。旧进度指向未下载章节时，只定位本机已有演出。
    const playable = e => e.hasMedia && (S.canDownload ? e.hasScene : e.hasScene !== false);
    const stage = playable(selected) ? selected : b.playable.find(playable);
    const shortcut = stage && (stage === selected
      ? btn('观看本章演出', () => openStage(stage.id), 'stage')
      : btn('定位已下载演出', () => locate(rows.indexOf(stage), true), 'stage'));
    viewEl.replaceChildren(banner(b, true, shortcut, fromStage), wrap, artDialog, quotes);
    wrap.append(metrics, strip, h('div', {class:'ss-tabrow'}, tabs, range), panel);
    rows.forEach((e, i) => {
      const button = btn(subtitle(e), () => locate(i));
      button.className = [recentLine(e) ? 'seen' : '', e === selected ? 'current' : ''].join(' ');
      button.textContent = '';
      strip.append(button);
    });
    const previews = new Map();
    async function scene(e) {
      if (!previews.has(e)) previews.set(e, api.scene(e.id, true).catch(() => null));
      return previews.get(e);
    }
    async function preview(e, row, rev) {
      const data = await scene(e);
      if (rev !== generation || !row.isConnected) return;
      const item = data?.audio?.items?.find(it => it.file && it.type !== 'choice' && it.speaker && it.speaker !== '旁白')
        || data?.audio?.items?.[0];
      if (item && item.file) {
        // 未读或无法定位的试听仍可主动播放，悬停和读屏时不提前透露角色、台词。
        const through = readThrough(e.id);
        const line = through < 0 || item.key == null ? -1 : readerLines(data).findIndex(l => l.id === item.key);
        const quote = line >= 0 && line <= through
          ? [item.speaker, text(item.text)].filter(Boolean).join('　') : '本章配音';
        row.append(sample(quote, api.audioUrl(e.id, item.file)));
      }
    }
    function stageAssets(e) {
      const downloadStage = () => download('stage', e);
      if (!e.hasMedia) return btn('下载本章演出', downloadStage, 'stage', 'ss-stage-dl');
      // 旧版即使只保存了底图也标有 hasMedia。保留演出入口，用户可独立检查并补齐。
      const wrap = h('div', { class: 'ss-stage-check' });
      const counts = h('span', { role: 'status' });
      const check = btn('检查立绘与表情', async () => {
        check.disabled = true;
        counts.textContent = '正在核对本章…';
        let repair = false;
        try {
          const res = await fetch(apiUrl('/api/setup/portraits?sceneId=' + encodeURIComponent(e.id)));
          const data = await res.json();
          if (!res.ok) {
            repair = res.status === 400;
            throw new Error(data.detail || '检查未完成，请重试');
          }
          const n = row => row.available + '/' + row.required;
          counts.textContent = '立绘 ' + n(data.character) + ' · 表情 ' + n(data.expression);
          repair = !!(data.character.missing || data.expression.missing);
        } catch (err) {
          counts.textContent = err.message || '检查未完成，请重试';
        } finally {
          check.disabled = false;
        }
        if (repair) wrap.replaceChildren(counts, btn('补齐本章演出', downloadStage, 'stage', 'ss-stage-dl'));
      }, 'stage', 'ss-stage-dl');
      wrap.append(counts, check);
      return wrap;
    }

    function chapters(rev) {
      const nodes = rows.map((e, i) => {
        const voice = h('div', { class: 'ss-choice' });
        if (e.hasAudio) {
          // 到达可见区域才加载试听。只读已生成文件。
          const start = () => preview(e, voice, rev);
          if ('IntersectionObserver' in window) {
            const io = new IntersectionObserver(events => {
              if (events.some(en => en.isIntersecting)) { io.disconnect(); start(); }
            });
            io.observe(voice);
            observers.push(io);
          } else setTimeout(start, 0);
        }
        if (!S.textOnly && e.hasScene !== false && S.mode !== 'dev-server') voice.append(h('a', { class: 'ss-generate', href: gen(e) }, e.hasAudio ? '配音管理' : '生成配音'));
        const local = !S.canDownload || e.hasScene;
        const caption = [e.tag, progress(e)].filter(Boolean).join('　·　');
        if (S.canDownload && e.id.startsWith('ak_')) voice.prepend(stageAssets(e));
        return h('article', { class: 'ss-row' + (e === selected ? ' is-last' : ''), tabindex: -1 },
          h('span', { class: 'ss-number' }, pad2(i + 1)),
          h('a', { class: 'ss-chapter', href: read(e) }, h('small', {}, caption || b.category), h('strong', {}, e.title)),
          h('span', { class: 'ss-status' + (e.hasAudio ? ' voiced' : '') }, e.hasAudio && icon('sound'), !local ? '正文未下载' : S.textOnly && !e.hasAudio ? '正文已下载' : dubLabel(e)),
          voice,
          h('div', { class: 'ss-links' }, local ? h('a', { href: read(e) }, icon('book'), '阅读')
              : btn('下载正文', () => download('chapter', e), 'book'),
            e.hasMedia && btn('演出', () => openStage(e.id), 'stage', 'ss-open-stage')));
      });
      panel.replaceChildren(...nodes);
    }
    const observers = [];
    const tabLabels = ['章节', '登场人物'];
    if (b.playable.length || b.category === '集成战略') tabLabels.push('剧情插画');
    if (b.playable.length) tabLabels.push('音乐');
    function choose(tab) {
      stop();
      activeTab = tab;
      range.hidden = tab === '章节';
      range.children[1].setAttribute('aria-pressed', String(!showAll));
      range.children[2].setAttribute('aria-pressed', String(showAll));
      observers.splice(0).forEach(io => io.disconnect());
      const rev = ++generation;
      for (const el of tabs.children) el.setAttribute('aria-pressed', String(el.textContent === tab));
      panel.className = 'ss-panel ss-t' + tabLabels.indexOf(tab);
      panel.replaceChildren();
      if (tab === '章节') chapters(rev);
      else collect(tab, rev);
    }
    S.disposeView = () => {
      generation++;
      observers.splice(0).forEach(io => io.disconnect());
      stop();
      artDialog.close();
      quotes.close();
    };

    function showImage(url, e, line) {
      const close = btn('关闭', () => artDialog.close());
      artDialog.replaceChildren(h('img', { src: url, alt: subtitle(e) }),
        h('div', { class: 'ss-between' }, h('span', {}, subtitle(e)),
          h('div', { class: 'ss-actions' }, h('a', { href: review(e, line ?? 0) }, line == null ? '回看本章' : '查看原文'), close)));
      artDialog.showModal();
    }
    function showQuotes(name, actor) {
      stop();
      const size = 12;
      let offset = 0;
      const list = h('div', { class: 'ss-quote-list' });
      const status = h('small', { 'aria-live': 'polite' });
      const prev = btn('上一页', () => { offset -= size; render(); }, 'back', 'icon-only');
      const next = btn('下一页', () => { offset += size; render(); }, 'next', 'icon-only');
      function render() {
        stop();
        const end = Math.min(offset + size, actor.lines.length);
        prev.disabled = offset === 0;
        next.disabled = end === actor.lines.length;
        status.textContent = (offset + 1) + '–' + end + ' / ' + actor.lines.length + ' 句';
        list.replaceChildren(...actor.lines.slice(offset, end).map(({e, body, line, url}) => {
          const neighbor = i => {
            const l = body[i];
            if (!l) return null;
            const phrase = text(pickText(l, 'zh'));
            return phrase && h('p', {}, (text(pickSpk(l, 'zh')) || '旁白') + '　' + phrase);
          };
          const phrase = text(pickText(body[line], 'zh'));
          return h('article', {},
            h('div', { class: 'ss-between' },
              h('small', {}, subtitle(e) + ' · 第 ' + (line + 1) + ' 句'),
              h('div', { class: 'ss-actions' }, url && sample(phrase, url), h('a', {href: review(e, line)}, '查看原文'))),
            neighbor(line - 1), h('p', {class: 'ss-spoken'}, phrase), neighbor(line + 1));
        }));
        list.scrollTop = 0;
      }
      quotes.replaceChildren(h('div', { class: 'ss-between' },
        h('strong', {id: 'ssActorTitle'}, name + ' · 台词回顾'),
        btn('关闭', () => quotes.close())),
      list, h('div', {class: 'ss-between'}, status, h('div', {class: 'ss-pager'}, prev, next)));
      render();
      quotes.showModal();
    }

    const tracks = new Map();
    async function collect(tab, rev) {
      const message = h('p', { class: 'ss-empty' }, '正在读取本地章节…');
      panel.append(message);
      const actors = new Map(), pictures = new Map(), music = new Map();
      const castTab = tab === '登场人物';
      let missed = 0, hidden = false;
      for (let i = 0; i < rows.length; i++) {
        if (rev !== generation) return;
        const e = rows[i];
        const through = showAll ? Infinity : readThrough(e.id);
        if (through < 0) { hidden = true; continue; }
        if (S.canDownload && !e.hasScene) { missed++; continue; }
        message.textContent = '正在读取本地章节　' + (i + 1) + ' / ' + rows.length;
        const data = await scene(e);
        if (rev !== generation) return;
        if (!data?.ok) { missed++; continue; }
        const body = readerLines(data);
        if (body.length > through + 1) hidden = true;
        const visible = body.slice(0, through + 1);
        if (castTab) {
          const audio = new Map((data.audio?.items || []).map(it => [it.key, it]));
          for (const [line, l] of visible.entries()) {
            const name = text(pickSpk(l, 'zh'));
            if (!name || /^[？?…]+$/.test(name) || name === '旁白' || !pickText(l, 'zh')) continue;
            if (!actors.has(name)) actors.set(name, { lines: [], scenes: new Map() });
            const a = actors.get(name);
            if (!a.scenes.has(e)) a.scenes.set(e, line);
            const item = audio.get(l.id);
            const url = item?.file && api.audioUrl(e.id, item.file);
            a.lines.push({ e, body: visible, line, url });
            if (!a.demo && url) a.demo = { url, text: text(l.zh) };
          }
        } else {
          for (const [line, l] of visible.entries()) {
            if (l.illustration && /^images\/[\w-]+\.png$/.test(l.illustration)) {
              const url = file('assets/' + l.illustration);
              if (!pictures.has(url)) pictures.set(url, { e, line });
            }
          }
          if (!tracks.has(e)) tracks.set(e, media(e));
          const lines = await tracks.get(e);
          if (rev !== generation) return;
          if (e.hasMedia && !lines.length) missed++;
          for (const {media: m, line} of alignedMedia(lines, body)) {
            if (!showAll && !(line <= through)) continue;
            if (['image', 'illustration'].includes(m.type)) {
              const url = asset(m.resource);
              if (url && !pictures.has(url)) pictures.set(url, { e, line });
            } else if (m.type === 'music') {
              const url = asset(m.loop || m.intro);
              if (url && !music.has(url)) music.set(url, e);
            }
          }
        }
        if (i % 4 === 3) await new Promise(resolve => setTimeout(resolve, 0));
      }
      if (rev !== generation) return;
      const nodes = [];
      if (castTab) {
        for (const [name, a] of [...actors].sort((x, y) => y[1].lines.length - x[1].lines.length)) {
          nodes.push(h('div', { class: 'ss-actor' },
            h('div', { class: 'ss-between' }, h('strong', {}, name),
              a.demo && sample(a.demo.text, a.demo.url, '试听台词')),
            h('div', {class: 'ss-between'}, h('small', {}, a.scenes.size + ' 章　/　' + a.lines.length + ' 句'),
              btn('台词回顾', () => showQuotes(name, a), 'next', 'ss-recall')),
            h('div', { class: 'ss-tags' }, ...[...a.scenes].map(([e, line]) =>
              h('a', { href: review(e, line), title: '回看首次发言 · ' + subtitle(e) }, pad2(rows.indexOf(e) + 1) + '　' + (e.tag || e.title))))));
        }
      } else if (tab === '剧情插画') {
        for (const [url, {e, line}] of pictures) {
          const img = h('img', { loading: 'lazy', src: url, alt: subtitle(e),
            onerror: () => { img.replaceWith(h('small', {}, '本机缺少这张插画')); button.disabled = true; } });
          const button = h('button', { onclick: () => showImage(url, e, line) }, img, h('span', {}, subtitle(e)));
          nodes.push(button);
        }
      } else {
        for (const [url, e] of music) {
          const title = url.split('/').pop().split('?')[0].replace(/(_loop|_intro)?\.mp3$/i, '');
          nodes.push(h('div', { class: 'ss-song' }, icon('sound'), h('div', {}, h('strong', {}, title),
            h('small', {}, '首次出现于 ' + subtitle(e))), sample(title, url, '播放')));
        }
      }
      panel.replaceChildren(...nodes);
      if (!nodes.length || missed) panel.append(h('p', { class: 'ss-empty' },
        !nodes.length && hidden ? '已读部分暂无' + tab + '。可切换到「显示全部」查看本机已下载的内容。' :
          !nodes.length && castTab && missed ? '下载正文后，就能查看角色台词。' :
          !nodes.length ? '本机暂未找到' + tab + '记录。' : missed + ' 章未下载或无法读取。'));
    }
    for (const label of tabLabels) tabs.append(btn(label, () => choose(label)));
    choose('章节');
    return true;
  }
  return { home, href, detail, playList, restore() { state.apply?.(); } };
};
