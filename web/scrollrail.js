/* ============================================================
   泰拉故事 · 滚动滑轨（自绘 scrollbar / structure rail）
   ------------------------------------------------------------
   为什么不用 ::-webkit-scrollbar：原生条太细、不能画结构刻度、也不能出
   章节气泡。这里在滚动容器右缘浮一条 12px 视觉轨道（16px 命中带，
   position:fixed/absolute，不挤压内容），上面画三类东西：

     · 刻度   marks() 给出的结构单元 → 1px × 6px 竖线（按内容比例定位）
     · 滑块   跟 scrollTop 联动的半透明 thumb（可拖）
     · 游标   视口顶部所在结构单元 → --accent 色 10px 发光短线

   交互：hover 出气泡（标题 + `n / total`，120ms ease-out 上浮）；
   点击刻度 → 跳到该结构单元开头，点击轨道空白 → 按比例平滑跳转；
   按住滑块拖动 → 连续滚动。

   性能：scroll 只做「记一个脏标记 + 一个 rAF」，帧内不查询 DOM，
   只写 transform；结构单元只在 refresh() / ResizeObserver 触发时才重算。

   用法：
     const rail = attachRail(document.scrollingElement, {
       marks: () => [{ label: '苦难摇篮', index: 0, y: 1234 }, ...],
       format: (i, total) => `${i + 1} / ${total}`,
       onJump: (mark) => {},
     });
     rail.refresh();   // 内容/结构变了（过滤、换语言、字体载入后）
     rail.destroy();

   实现结构参考了 DSH 的 turn 导航轨（dsh-client-ui-chat / TurnNavigator）：
   同一套「slot + 绝对定位刻度 + preview 气泡 + 120ms ease-out」的骨架，
   这里改写成无依赖的原生版本，并补上比例滑块、拖动与窗口滚动支持。
   ============================================================ */
'use strict';
(function (global) {
  const doc = global.document;
  if (!doc) return;

  const DEFAULTS = {
    name: 'rail',
    ariaLabel: '滚动滑轨',
    /* 结构单元上限：目录有 1300+ 个 activity 分组，全画出来是一条实线，
       按像素密度抽样（首尾必留），hover/跳转仍按完整列表取最近的单元。 */
    maxMarks: 110,
    minGap: 6,            /* 两个刻度至少错开 6px，避免叠成实线 */
    minThumb: 28,         /* 滑块最短高度 */
    hitSlop: 6,           /* 点击刻度命中半径（px） */
    activeOffset: 2,      /* 判定「视口顶部」的容差 */
    format: (i, total) => `${i + 1} / ${total}`,
    top: 0,
    bottom: 0,
  };

  let liveRails = 0;

  const clamp = (n, a, b) => (n < a ? a : n > b ? b : n);
  const reducedMotion = () => {
    try { return global.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch { return false; }
  };
  const motion = (want) => (want === 'smooth' && !reducedMotion() ? 'smooth' : 'auto');

  function isWindowScroller(el) {
    return !el || el === global || el === doc || el === doc.documentElement || el === doc.body
      || el === doc.scrollingElement;
  }

  function px(v) {
    return typeof v === 'number' ? v + 'px' : String(v);
  }

  /**
   * 给一个滚动容器挂上滑轨。
   * @param {Element|Window|Document} scrollerEl 滚动容器；窗口滚动传 document.scrollingElement / window
   * @param {object} opts
   *   marks()   → [{ label, index, y }]  y 是结构单元在内容坐标系里的偏移
   *   format(i, total) → string
   *   onJump(mark) → void
   *   top/bottom       窗口模式下的固定内缩（px 或 CSS 长度）
   *   mount            滑轨挂载点（元素滚动时默认容器父节点）
   *   maxMarks/minGap  刻度密度
   * @returns {{refresh:Function,destroy:Function,debug:Function,element:Element}}
   */
  function attachRail(scrollerEl, opts) {
    const options = Object.assign({}, DEFAULTS, opts || {});
    const win = isWindowScroller(scrollerEl);
    const scroller = win ? (doc.scrollingElement || doc.documentElement) : scrollerEl;
    if (!scroller || typeof scroller.scrollTop !== 'number') return null;

    /* ---------------- 运行时状态 ---------------- */
    let marks = [];             /* 完整结构单元（已按 y 排序） */
    let ticks = [];             /* 实际画出来的刻度 [{ i, pos, el }] */
    let maxScroll = 0;
    let contentH = 0;
    let viewH = 0;
    let trackH = 0;
    let thumbH = 0;
    let travel = 0;             /* 滑块可移动距离 = trackH - thumbH */
    let ratio = 0;
    let activeIdx = -1;
    let raf = 0;
    let pendingRefresh = true;
    let destroyed = false;
    let trackRect = null;
    let lastAria = -1;
    let mountRestore = null;
    const stats = { scroll: 0, frames: 0, refreshes: 0, markCalls: 0, jumps: 0 };

    /* ---------------- DOM ---------------- */
    const host = doc.createElement('div');
    host.className = 'scrollrail-host';
    host.dataset.rail = String(options.name || 'rail');

    const rail = doc.createElement('div');
    rail.className = 'scrollrail';
    rail.setAttribute('role', 'scrollbar');
    rail.setAttribute('aria-orientation', 'vertical');
    rail.setAttribute('aria-label', String(options.ariaLabel || ''));
    rail.setAttribute('aria-valuemin', '0');
    rail.setAttribute('aria-valuemax', '100');
    rail.tabIndex = 0;

    const track = doc.createElement('div');
    track.className = 'scrollrail-track';

    const marksBox = doc.createElement('div');
    marksBox.className = 'scrollrail-marks';

    const thumb = doc.createElement('div');
    thumb.className = 'scrollrail-thumb';

    const cursor = doc.createElement('div');
    cursor.className = 'scrollrail-cursor';
    cursor.setAttribute('aria-hidden', 'true');

    const hoverLine = doc.createElement('div');
    hoverLine.className = 'scrollrail-hover';
    hoverLine.setAttribute('aria-hidden', 'true');

    track.append(marksBox, thumb, hoverLine, cursor);

    const bubble = doc.createElement('div');
    bubble.className = 'scrollrail-bubble';
    bubble.setAttribute('role', 'tooltip');
    const bLabel = doc.createElement('b');
    bLabel.className = 'scrollrail-bubble-label';
    const bMeta = doc.createElement('span');
    bMeta.className = 'scrollrail-bubble-meta';
    bubble.append(bLabel, bMeta);

    rail.append(track, bubble);
    host.append(rail);

    /* ---------------- 挂载与定位 ---------------- */
    const mount = options.mount || (win ? doc.body : (scroller.parentElement || doc.body));
    mount.appendChild(host);

    if (win) {
      host.style.position = 'fixed';
      host.style.top = px(options.top);
      host.style.bottom = px(options.bottom);
      const isLeft = (options.side || 'right') === 'left';
      if (isLeft) { host.style.left = '0px'; host.style.right = 'auto'; }
      else { host.style.right = '0px'; host.style.left = 'auto'; }
      host.classList.toggle('is-left', isLeft);
      if (!doc.documentElement.classList.contains('scrollrail-native-off')) {
        doc.documentElement.classList.add('scrollrail-native-off');
      }
    } else {
      scroller.classList.add('scrollrail-hide-native');
      const pos = global.getComputedStyle(mount).position;
      if (pos === 'static') {
        mountRestore = mount.style.position;
        mount.style.position = 'relative';
      }
      host.style.position = 'absolute';
    }

    function placeElementHost() {
      if (win) return;
      const sr = scroller.getBoundingClientRect();
      const mr = mount.getBoundingClientRect();
      host.style.top = (sr.top - mr.top) + 'px';
      host.style.height = Math.max(0, sr.height) + 'px';
      const isLeft = (options.side || 'right') === 'left';
      host.classList.toggle('is-left', isLeft);
      if (isLeft) {
        host.style.left = (sr.left - mr.left) + 'px';
        host.style.right = 'auto';
      } else {
        host.style.right = Math.max(0, mr.right - sr.right) + 'px';
        host.style.left = 'auto';
      }
    }

    /* ---------------- 计算（只在 refresh 里读布局） ---------------- */
    function measure() {
      placeElementHost();
      viewH = win ? (global.innerHeight || doc.documentElement.clientHeight) : scroller.clientHeight;
      contentH = scroller.scrollHeight;
      maxScroll = Math.max(0, contentH - viewH);
      trackH = track.clientHeight;
      if (trackH <= 0) {
        thumbH = 0;
        travel = 0;
        return;
      }
      const frac = contentH > 0 ? viewH / contentH : 1;
      thumbH = clamp(Math.round(trackH * frac), Math.min(options.minThumb, trackH), trackH);
      travel = Math.max(0, trackH - thumbH);
      trackRect = null; /* 尺寸变了，指针命中用的矩形要重新取 */
    }

    function markPos(y) {
      if (travel <= 0 || maxScroll <= 0) return 0;
      return (clamp(y, 0, maxScroll) / maxScroll) * travel;
    }

    function rebuildTicks() {
      /* 先按 maxMarks 抽样，再按 minGap 去掉叠在一起的刻度 */
      const n = marks.length;
      const cap = Math.max(2, Math.floor(options.maxMarks) || 2);
      const idxs = [];
      if (n <= cap) {
        for (let i = 0; i < n; i++) idxs.push(i);
      } else {
        const step = (n - 1) / (cap - 1);
        for (let k = 0; k < cap; k++) idxs.push(Math.round(k * step));
      }
      const frag = doc.createDocumentFragment();
      const out = [];
      let lastPos = -1e9;
      for (const i of idxs) {
        const pos = markPos(marks[i].y);
        if (out.length && pos - lastPos < options.minGap) continue;
        const el = doc.createElement('i');
        el.className = 'scrollrail-mark';
        el.dataset.i = String(i);
        el.dataset.y = String(Math.round(marks[i].y));
        el.style.transform = `translateY(${pos}px)`;
        frag.appendChild(el);
        out.push({ i, pos, el });
        lastPos = pos;
      }
      marksBox.replaceChildren(frag);
      ticks = out;
    }

    /* ---------------- 逐帧更新（scroll 只走这里） ---------------- */
    function update() {
      if (destroyed) return;
      const st = win ? (global.scrollY || scroller.scrollTop || 0) : scroller.scrollTop;
      ratio = maxScroll > 0 ? clamp(st / maxScroll, 0, 1) : 0;

      const top = Math.round(ratio * travel * 100) / 100;
      thumb.style.transform = `translateY(${top}px)`;

      const off = maxScroll <= 4 || trackH <= 0;
      if (off !== rail.classList.contains('is-off')) rail.classList.toggle('is-off', off);

      const next = findActive(st);
      if (next !== activeIdx) {
        activeIdx = next;
        if (next >= 0 && next < marks.length) {
          cursor.style.transform = `translateY(${markPos(marks[next].y)}px)`;
          cursor.classList.add('is-on');
        } else {
          cursor.classList.remove('is-on');
        }
      }
      const aria = Math.round(ratio * 100);
      if (aria !== lastAria) {
        lastAria = aria;
        rail.setAttribute('aria-valuenow', String(aria));
      }
      stats.frames++;
    }

    function findActive(st) {
      if (!marks.length) return -1;
      const y = st + options.activeOffset;
      let lo = 0;
      let hi = marks.length - 1;
      let hit = -1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (marks[mid].y <= y) { hit = mid; lo = mid + 1; }
        else hi = mid - 1;
      }
      return hit < 0 ? 0 : hit;
    }

    function refreshNow() {
      if (destroyed) return;
      let raw = [];
      try {
        stats.markCalls++;
        raw = typeof options.marks === 'function' ? (options.marks() || []) : (options.marks || []);
      } catch (err) {
        console.warn('[rail] marks() 失败', err);
        raw = marks.map((m) => m.raw || m);
      }
      const list = [];
      for (let i = 0; i < raw.length; i++) {
        const m = raw[i];
        if (!m) continue;
        const y = Number(m.y);
        if (!Number.isFinite(y)) continue;
        list.push({
          raw: m,
          label: m.label == null ? '' : String(m.label),
          index: Number.isFinite(m.index) ? m.index : i,
          y: Math.max(0, y),
        });
      }
      list.sort((a, b) => a.y - b.y);
      marks = list;
      measure();
      rebuildTicks();
      activeIdx = -2; /* 强制下一帧重算 */
      stats.refreshes++;
      update();
    }

    function schedule(kind) {
      if (destroyed) return;
      if (kind === 'refresh') pendingRefresh = true;
      if (!raf) raf = global.requestAnimationFrame(tick);
    }

    function tick() {
      raf = 0;
      if (destroyed) return;
      if (pendingRefresh) {
        pendingRefresh = false;
        refreshNow();
        return;
      }
      update();
    }

    /* ---------------- 指针：hover 气泡 / 点击 / 拖动 ---------------- */
    let down = null;

    function scrollTopNow() {
      return win ? (global.scrollY || scroller.scrollTop || 0) : scroller.scrollTop;
    }

    function setScroll(top, behavior) {
      const t = clamp(top, 0, maxScroll);
      if (win) {
        global.scrollTo({ top: t, behavior: motion(behavior) });
      } else if (motion(behavior) === 'smooth' && typeof scroller.scrollTo === 'function') {
        scroller.scrollTo({ top: t, behavior: 'smooth' });
      } else {
        scroller.scrollTop = t;
      }
    }

    function railRect() {
      if (!trackRect) {
        const r = track.getBoundingClientRect();
        trackRect = { top: r.top, height: trackH || r.height };
      }
      return trackRect;
    }

    function pointerY(ev) {
      return clamp(ev.clientY - railRect().top, 0, Math.max(1, trackH));
    }

    /* 轨道像素 → 内容坐标（和刻度使用同一套 travel 映射） */
    function contentAt(py) {
      if (travel <= 0) return 0;
      return (clamp(py, 0, travel) / travel) * maxScroll;
    }

    function nearestMark(y) {
      if (!marks.length) return -1;
      let lo = 0;
      let hi = marks.length - 1;
      let near = -1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (marks[mid].y <= y) { near = mid; lo = mid + 1; }
        else hi = mid - 1;
      }
      if (near < 0) return 0;
      if (near + 1 < marks.length) {
        const d0 = Math.abs(marks[near].y - y);
        const d1 = Math.abs(marks[near + 1].y - y);
        if (d1 < d0) return near + 1;
      }
      return near;
    }

    function tickAt(py) {
      let best = -1;
      let bestD = Infinity;
      for (const t of ticks) {
        const d = Math.abs(t.pos - py);
        if (d < bestD) { bestD = d; best = t.i; }
      }
      /* 当前单元游标也当作一根刻度参与命中 */
      if (activeIdx >= 0) {
        const d = Math.abs(markPos(marks[activeIdx].y) - py);
        if (d <= options.hitSlop && d < bestD) { best = activeIdx; bestD = d; }
      }
      return bestD <= options.hitSlop ? best : -1;
    }

    function showBubble(py) {
      if (!marks.length) { bubble.classList.remove('is-on'); rail.classList.remove('is-hovering'); return; }
      const idx = nearestMark(contentAt(py));
      const m = marks[idx];
      bLabel.textContent = m.label || `第 ${idx + 1} 段`;
      let meta = '';
      try { meta = String(options.format(idx, marks.length)); } catch { meta = `${idx + 1} / ${marks.length}`; }
      /* 气泡里再补一个上级分类（目录的「分类 / 活动」），没有就只显示序号 */
      if (m.raw && m.raw.group && m.raw.group !== m.label) meta = `${m.raw.group} · ${meta}`;
      bMeta.textContent = meta;

      /* 悬停指示线落在「该结构单元自己的刻度位置」：即使它被密度抽样跳过，
         也能看到指针当前指向的是哪一段（而不是指针坐标本身）。 */
      hoverLine.style.transform = `translateY(${markPos(m.y)}px)`;
      rail.classList.add('is-hovering');

      /* 先让内容定高，再按轨道坐标把气泡夹在轨道内 */
      bubble.classList.add('is-on');
      const bh = bubble.offsetHeight || 40;
      const bt = clamp(py - bh / 2, 2, Math.max(2, trackH - bh - 2));
      bubble.style.top = bt + 'px';
    }

    function hideBubble() {
      bubble.classList.remove('is-on');
      rail.classList.remove('is-hovering');
      hoverLine.style.transform = 'translateY(-20px)';
    }

    function jumpTo(idx) {
      const m = marks[idx];
      if (!m) return;
      stats.jumps++;
      setScroll(m.y, 'smooth');
      if (typeof options.onJump === 'function') {
        try { options.onJump(m.raw || m); } catch (err) { console.warn('[rail] onJump 失败', err); }
      }
    }

    function onPointerDown(ev) {
      if (ev.button !== 0 || destroyed || maxScroll <= 0) return;
      ev.preventDefault();
      try { rail.setPointerCapture(ev.pointerId); } catch { /* 合成事件没有 pointerId */ }
      const py = pointerY(ev);
      const thumbTop = ratio * travel;
      const onThumb = py >= thumbTop - 2 && py <= thumbTop + thumbH + 2;
      down = {
        py,
        startTop: scrollTopNow(),
        onThumb,
        grab: py - thumbTop,
        moved: false,
      };
      rail.classList.add('is-pressed');
      if (onThumb) rail.classList.add('is-dragging');
      hideBubble();
    }

    function onPointerMove(ev) {
      if (destroyed) return;
      const py = pointerY(ev);
      if (!down) {
        showBubble(py);
        return;
      }
      if (!down.moved && Math.abs(py - down.py) > 2) {
        down.moved = true;
        rail.classList.add('is-dragging');
      }
      if (!down.moved) return;
      if (down.onThumb) {
        const top = clamp(py - down.grab, 0, travel);
        setScroll(travel > 0 ? (top / travel) * maxScroll : 0, 'auto');
      } else {
        setScroll(contentAt(py), 'auto');
      }
    }

    function onPointerUp(ev) {
      if (!down) return;
      const wasDrag = down.moved;
      const wasThumb = down.onThumb;
      down = null;
      rail.classList.remove('is-pressed', 'is-dragging');
      try { rail.releasePointerCapture(ev.pointerId); } catch { /* noop */ }
      if (wasDrag || wasThumb) return;
      const py = pointerY(ev);
      const idx = tickAt(py);
      if (idx >= 0) jumpTo(idx);
      else {
        stats.jumps++;
        setScroll(contentAt(py), 'smooth');
      }
    }

    function onPointerLeave() {
      if (!down) hideBubble();
    }

    function onKeyDown(ev) {
      if (destroyed) return;
      const page = Math.max(120, viewH * 0.85);
      let d = 0;
      if (ev.key === 'ArrowDown') d = 60;
      else if (ev.key === 'ArrowUp') d = -60;
      else if (ev.key === 'PageDown' || ev.key === ' ') d = page;
      else if (ev.key === 'PageUp') d = -page;
      else if (ev.key === 'Home') d = -maxScroll;
      else if (ev.key === 'End') d = maxScroll;
      else return;
      ev.preventDefault();
      setScroll(scrollTopNow() + d, 'auto');
    }

    function onPointerEnter() {
      trackRect = null;
      railRect();
    }

    rail.addEventListener('pointerdown', onPointerDown);
    rail.addEventListener('pointermove', onPointerMove);
    rail.addEventListener('pointerup', onPointerUp);
    rail.addEventListener('pointercancel', onPointerUp);
    rail.addEventListener('pointerleave', onPointerLeave);
    rail.addEventListener('pointerenter', onPointerEnter);
    rail.addEventListener('keydown', onKeyDown);

    /* ---------------- 滚动 / 尺寸驱动 ---------------- */
    const onScroll = () => {
      stats.scroll++;
      schedule('update');
    };
    /* scroll 事件只记脏标记，真正写样式在 rAF 里（滚动事件可以远多于帧） */
    if (win) global.addEventListener('scroll', onScroll, { passive: true });
    else scroller.addEventListener('scroll', onScroll, { passive: true });

    let ro = null;
    if (typeof global.ResizeObserver === 'function') {
      ro = new global.ResizeObserver(() => schedule('refresh'));
      ro.observe(scroller);                     /* 视口/容器尺寸 */
      const content = win ? doc.body : scroller.firstElementChild;
      if (content) ro.observe(content);         /* 内容高度（过滤、图片、换语言） */
    }

    const onResize = () => schedule('refresh');
    if (win) global.addEventListener('resize', onResize);

    /* 首帧 */
    schedule('refresh');

    /* ---------------- 句柄 ---------------- */
    function destroy() {
      if (destroyed) return;
      destroyed = true;
      if (raf) global.cancelAnimationFrame(raf);
      raf = 0;
      if (win) global.removeEventListener('scroll', onScroll);
      else scroller.removeEventListener('scroll', onScroll);
      if (win) global.removeEventListener('resize', onResize);
      if (ro) { try { ro.disconnect(); } catch { /* noop */ } }
      scroller.classList.remove('scrollrail-hide-native');
      if (mountRestore !== null) mount.style.position = mountRestore;
      host.remove();
      liveRails = Math.max(0, liveRails - 1);
      if (liveRails === 0) doc.documentElement.classList.remove('scrollrail-native-off');
    }

    liveRails++;

    return {
      element: host,
      refresh: () => schedule('refresh'),
      destroy,
      /* 给探针/调试用：证明 scroll 次数远大于帧内更新次数、marks() 只在 refresh 里调用 */
      debug: () => ({
        marks: marks.length,
        ticks: ticks.length,
        active: activeIdx,
        activeLabel: activeIdx >= 0 && marks[activeIdx] ? marks[activeIdx].label : '',
        sampleLabels: marks.slice(0, 6).map((m) => m.label),
        maxScroll,
        thumbH,
        travel,
        ratio: Math.round(ratio * 1000) / 1000,
        scrollEvents: stats.scroll,
        frames: stats.frames,
        refreshes: stats.refreshes,
        markCalls: stats.markCalls,
      }),
    };
  }

  global.attachRail = attachRail;
  global.ScrollRail = { attachRail };
})(window);
