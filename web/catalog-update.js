'use strict';
// 仅检查目录。后端统一节流，前端从不自动提交下载任务。
window.catalogUpdates = (() => {
  const key = 'ts.catalog.autoCheck';
  function enabled() {
    try { return localStorage.getItem(key) !== 'off'; } catch { return false; }
  }

  function bind(input, changed) {
    input.checked = enabled();
    input.addEventListener('change', () => {
      try { localStorage.setItem(key, input.checked ? 'on' : 'off'); }
      catch { input.checked = false; }
      changed?.();
    });
  }

  function describe(c, snapshot = false) {
    if (!c) return '';
    const count = snapshot ? c.snapshotCount : c.count;
    if (!count) return '';
    const stamp = String((snapshot ? c.snapshotAt : c.updatedAt) || '').slice(0, 10);
    const source = snapshot || c.builtIn || c.source === 'snapshot' ? '内置目录' :
      c.source === 'gamedata' ? '备用目录' : '本地目录';
    return [source, Number(count).toLocaleString('zh-CN') + ' 条', stamp].filter(Boolean).join(' · ');
  }

  function notice(result) {
    if (!result?.available) return '';
    return result.added > 0 ? '新增 ' + Number(result.added).toLocaleString('zh-CN') + ' 条剧情' : '目录有更新';
  }

  // 中途移出当前页面、发起手动更新或关闭开关时，忽略旧请求的结果。
  function check(url, onResult) {
    let timer, stopped = false;
    const started = Date.now();
    const controller = new AbortController();
    function next() {
      if (Date.now() - started < 90000) timer = setTimeout(poll, 1500);
      else onResult({status: 'failed', hint: '检查更新超时，稍后可手动更新。'});
    }
    async function poll() {
      if (stopped || !enabled()) return;
      const endpoint = url();
      if (!endpoint) return next();
      try {
        const response = await fetch(endpoint, {cache: 'no-store', signal: controller.signal});
        if (!response.ok) return;
        const result = await response.json();
        if (stopped || !enabled()) return;
        onResult(result);
        if (result.status === 'checking') next();
      } catch { /* 本地服务可能尚未启动。手动刷新仍然可用。 */ }
    }
    timer = setTimeout(poll, 1000);
    return () => {
      stopped = true;
      clearTimeout(timer);
      controller.abort();
    };
  }
  return { bind, describe, check, notice };
})();
