/* 剧情演出使用原生底图坐标。URL 片段只在播放器内部区分共用底图的多个表情。 */
(function () {
  'use strict';
  const overlays = new Map();
  const latest = new WeakMap();
  const faces = new Map();
  const part = /^[a-z0-9_#$-]{1,140}$/i;
  const marker = '#ts-face=';
  function index(link, assetBase) {
    overlays.clear();
    const groups = typeof link === 'string' ? JSON.parse(link) : link;
    for (const [name, meta] of Object.entries(groups || {})) {
      if (!Array.isArray(meta?.groups) || !meta.groups.length || !Array.isArray(meta.array)) continue;
      for (const v of meta.array) {
        if (!v?.face || v.image || !Number.isInteger(v.group) || typeof v.name !== 'string') continue;
        const group = meta.groups[v.group];
        if (group?.mode !== 'face_overlay' || typeof group.base !== 'string' || typeof v.face !== 'string') continue;
        const file = v.face.split('/');
        if (file.length !== 2 || !file.every(p => part.test(p)) || file[0].toLowerCase() !== name.toLowerCase()
            || group.base.split('/')[0].toLowerCase() !== name.toLowerCase() || group.base === v.face) continue;
        const r = group.faceRect || group.facerect;
        if (!r || ![r.x, r.y, r.w, r.h].every(Number.isInteger)
            || r.x < 0 || r.y < 0 || r.w <= 0 || r.h <= 0 || r.w > 2048 || r.h > 2048) continue;
        const url = assetBase + 'characters/' + file.map(encodeURIComponent).join('/') + '.png';
        overlays.set(v.name.toLowerCase(), { url, r });
      }
    }
  }

  function tag(key, url) {
    return overlays.has(key) && url ? url + marker + encodeURIComponent(key) : url;
  }

  function image(url) {
    return new Promise(resolve => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => resolve(null);
      img.src = url;
    });
  }

  function loadFace(url) {
    if (!faces.has(url)) {
      if (faces.size >= 64) faces.delete(faces.keys().next().value);
      const pending = image(url);
      faces.set(url, pending);
      // 缺图可能刚刚补下，不能把一次失败保留到退出播放器。
      pending.then(result => { if (!result && faces.get(url) === pending) faces.delete(url); });
    }
    return faces.get(url);
  }

  // 先到的底图可以直接显示。只有当前台词仍占用此画布时才允许异步结果落下。
  function draw(canvas, url, render) {
    const ticket = {};
    latest.set(canvas, ticket);
    const at = typeof url === 'string' ? url.lastIndexOf(marker) : -1;
    const patch = at < 0 ? null : overlays.get(decodeURIComponent(url.slice(at + marker.length)));
    const body = image(at < 0 ? url : url.slice(0, at));
    let face = null;
    let portrait = null;
    function paint() {
      if (!portrait || latest.get(canvas) !== ticket) return;
      render(portrait, (ctx, w, h) => {
        if (!face) return;
        const r = patch.r;
        const iw = portrait.naturalWidth, ih = portrait.naturalHeight;
        if (r.x + r.w > iw || r.y + r.h > ih) return;
        // 先清除默认五官，再叠加带透明边缘的脸片。黑色遮罩最后统一施加。
        ctx.save();
        ctx.scale(w / iw, h / ih);
        ctx.clearRect(r.x, r.y, r.w, r.h);
        ctx.drawImage(face, r.x, r.y, r.w, r.h);
        ctx.restore();
      });
    }
    if (patch) loadFace(patch.url).then(img => { if (img) { face = img; paint(); } });
    body.then(img => { portrait = img; paint(); });
  }

  // CharacterCutin 移动的是裁切框的背景位置。保持引擎原有的缩放和动画，
  // 只在有拆分表情时用等尺寸的合成画布替代背景，避免导出或重新编码图片。
  const cutins = new WeakMap();
  function cutin(el, url, w, h, x, y) {
    const previous = cutins.get(el);
    if (previous) {
      previous.observer.disconnect();
      previous.canvas.remove();
      cutins.delete(el);
    }
    const body = String(url || '').split(marker)[0];
    el.style.backgroundSize = w + 'px ' + h + 'px';
    el.style.backgroundPosition = x + 'px ' + y + 'px';
    el.style.backgroundImage = body ? 'url(' + JSON.stringify(body) + ')' : 'none';
    if (!body || body === url) return;

    const canvas = document.createElement('canvas');
    const sync = () => {
      canvas.style.left = el.style.backgroundPositionX;
      canvas.style.top = el.style.backgroundPositionY;
    };
    Object.assign(canvas.style, { position: 'absolute', pointerEvents: 'none',
      width: w + 'px', height: h + 'px' });
    const observer = new MutationObserver(sync);
    cutins.set(el, { canvas, observer });
    draw(canvas, url, (img, apply) => {
      if (cutins.get(el)?.canvas !== canvas) return;
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(img, 0, 0);
      apply(ctx, canvas.width, canvas.height);
      if (canvas.parentNode === el) return;
      el.style.overflow = 'hidden';
      el.style.backgroundImage = 'none';
      sync();
      el.appendChild(canvas);
      observer.observe(el, { attributes: true, attributeFilter: ['style'] });
    });
  }

  window.TerraStoryFaces = { index, tag, draw, cutin };
})();
