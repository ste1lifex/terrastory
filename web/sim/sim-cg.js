/* CGItem 使用透明原图及独立的位移、缩放、旋转与透明度。与引擎的 ShowItem 分开管理。 */
(function () {
  'use strict';
  var analyze = window.txt_analyze;
  var cfg = window.__SIM_CFG__;
  var root = document.getElementById('sys_item');
  if (!root || !cfg || typeof analyze !== 'function') return;

  function number(value, fallback) {
    return value != null && value !== '' && Number.isFinite(+value) ? +value : fallback;
  }
  function position(value, fallback) {
    var pair = String(value || '').split(',');
    return pair.length === 2 ? [number(pair[0], 0) * .75, number(pair[1], 0) * -.75] : fallback;
  }
  function layers() {
    return Array.from(root.querySelectorAll('[data-ts-cg]'));
  }
  function show(opts, name) {
    var id = String(opts.id || name);
    layers().forEach(function (layer) {
      if (layer.dataset.tsCg === id) layer.remove();
    });
    var layer = document.createElement('div');
    layer.dataset.tsCg = id;
    layer.dataset.image = name;
    layer.style.cssText = 'position:absolute;left:50%;top:50%;width:0;height:0;pointer-events:none';
    layer.style.zIndex = String(Math.round(number(opts.layer, 1)));
    var img = new Image();
    img.alt = '';
    img.style.cssText = 'position:absolute;max-width:none;max-height:none;transform:translate(-50%,-50%) scale(.75)';
    img.onerror = function () {
      (window.__SIM_MISSING_CG__ || (window.__SIM_MISSING_CG__ = [])).push(name);
      console.error('[cgitem] 图片缺失', name);
    };
    var path = (window.__SIM_BACK__ || {})[name] || '';
    if (/^https?:\/\//i.test(path)) img.src = path;
    else img.src = cfg.assetBase + (path.startsWith('/assets/') ? path.slice(8) : 'images/' + name + '.png');
    layer.appendChild(img);
    root.appendChild(layer);
    var start = position(opts.pfrom, [0, 0]);
    var end = position(opts.pto, start);
    var x = function (p) { return p[0] + 'px ' + p[1] + 'px'; };
    function tween(prop, from, to, duration) {
      layer.style[prop] = to;
      if (window.system.flag.skip < 150 && from !== to && duration > 0) {
        layer.animate([{ [prop]: from }, { [prop]: to }], {duration: duration * 1000, easing: 'linear'});
      }
    }
    tween('translate', x(start), x(end), number(opts.pduration, 0));
    ['scale', 'rotate', 'opacity'].forEach(function (prop, i) {
      var k = 'sra'[i], unit = i === 1 ? 'deg' : '', sign = i === 1 ? -1 : 1;
      var from = number(opts[k + 'from'], i === 1 ? 0 : 1);
      var to = number(opts[k + 'to'], from);
      tween(prop, sign * from + unit, sign * to + unit, number(opts[k + 'duration'], 0));
    });
  }

  window.txt_analyze = function (txt) {
    var m = /^\s*\[\s*(hidecgitem|cgitem)\s*(?:\((.*)\))?\s*\]\s*$/i.exec(txt);
    if (!m || window.system.decision.mode) return analyze.apply(this, arguments);
    var opts = m[2] ? m[2].toObject() : {};
    var name = String(opts.image || '').toLowerCase();
    if (m[1].toLowerCase() === 'cgitem') {
      if (!/^[a-z0-9_-]+$/.test(name)) return -1;
      show(opts, name);
    } else {
      var ms = Math.max(0, number(opts.fadetime, 0)) * 1000;
      layers().forEach(function (layer) {
        if (opts.id && layer.dataset.tsCg !== String(opts.id)) return;
        if (name && layer.dataset.image !== name) return;
        if (!ms || window.system.flag.skip >= 150) { layer.remove(); return; }
        var faded = layer.animate([{opacity: getComputedStyle(layer).opacity}, {opacity: 0}], ms);
        faded.onfinish = function () { layer.remove(); };
      });
      if (ms && opts.block === 'true' && window.system.flag.skip < 150) {
        window.fun_delay('block', ms / 1000);
        return 2;
      }
    }
    return 1;
  };
})();
