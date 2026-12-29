'use strict';
// 六个标签跨越多个 HTML 文档。把临时筛选留在当前历史项，后退时再恢复。
(function () {
  function remember(values) {
    try { history.replaceState({ ...history.state, ...values }, ''); }
    catch { /* 历史不可写时仍可正常切页 */ }
  }
  window.tsNavigation = { remember };

  // 故事详情属于目录或演出。仅从对应列表进入时，返回按钮才退回那条历史。
  window.addEventListener('hashchange', e => {
    if (!location.hash.startsWith('#/story/') || history.state?.storyParent) return;
    const from = new URL(e.oldURL).hash || '#/';
    const stage = new URLSearchParams(location.hash.split('?')[1]).get('from') === 'play';
    if (from === (stage ? '#/play' : '#/')) remember({ storyParent: from });
  });
  document.addEventListener('click', e => {
    if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    const link = e.target.closest('a');
    if (!link) return;
    const current = link.matches('#nav .nav-links [aria-current="page"]');
    if (location.hash.startsWith('#/story/') && (current || link.matches('.ss-back'))) {
      if (history.state?.storyParent === link.hash && history.length > 1) {
        e.preventDefault();
        history.back();
      }
      return;
    }
    if (!current || document.body.classList.contains('view-play')) return;
    e.preventDefault();
    if (link.dataset.page === 'search') document.querySelector('#q')?.focus();
  });

  // 桌面窗口没有浏览器工具栏。先处理历史快捷键，避免它被播放器当成逐句翻页。
  window.addEventListener('keydown', e => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || !e.altKey) return;
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    e.stopPropagation();
    if (!e.repeat) history.go(e.key === 'ArrowLeft' ? -1 : 1);
  }, true);
})();
