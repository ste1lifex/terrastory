'use strict';
/**
 * 渲染层唯一的本地能力入口。
 * 只暴露读文件 / 读进度 / 拼资源 URL / 后端地址，不给 fs、不给 require。
 *
 * 后端地址：主进程启动 uvicorn 后把 `--ts-api-base=http://127.0.0.1:<port>` 写进
 * 本进程的 argv，这里读出来放进 window.tsApiBase；页面里的 fetch 都走
 * `apiBase() + '/api/...'`（浏览器模式留空 = 同源 /api）。
 * 后端重启可能换端口，所以 apiBase() 是实时取值（主进程会推 ts:backend 事件）。
 */
const { contextBridge, ipcRenderer } = require('electron');

const argOf = (k) => {
  const hit = process.argv.find((a) => a.startsWith(`--${k}=`));
  return hit ? hit.split('=').slice(1).join('=') : '';
};

const trimBase = (s) => String(s || '').replace(/\/+$/, '');

// 窗口创建时的初始值（后端可能还没起来 → 空串，页面会等 ts:backend 事件）
let apiBase = trimBase(argOf('ts-api-base'));

ipcRenderer.on('ts:backend', (_e, st) => {
  if (st && typeof st.base === 'string') apiBase = trimBase(st.base);
});

const encodePath = (rel) => String(rel)
  .split('/')
  .map((s) => encodeURIComponent(s))
  .join('/');

contextBridge.exposeInMainWorld('tsApiBase', apiBase);

contextBridge.exposeInMainWorld('terrastory', {
  mode: 'electron',
  versions: {
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
  },
  /** 主进程发起整页跳转（渲染层直接改 location 到 tstory:// 会被拦） */
  nav: (url) => ipcRenderer.invoke('ts:nav', url),
  boot: () => ipcRenderer.invoke('ts:boot'),
  scene: (id) => ipcRenderer.invoke('ts:scene', id),
  media: (id) => ipcRenderer.invoke('ts:media', id),
  sfx: (id) => ipcRenderer.invoke('ts:sfx', id),
  locator: () => ipcRenderer.invoke('ts:locator'),
  progressAll: () => ipcRenderer.invoke('ts:progress:all'),
  progressGet: (id) => ipcRenderer.invoke('ts:progress:get', id),
  progressSet: (id, val) => ipcRenderer.invoke('ts:progress:set', id, val),
  /** 后端 base URL（实时：后端重启换端口后也是最新值；未就绪时为空串） */
  apiBase: () => apiBase,
  openMirror: (url) => ipcRenderer.invoke('ts:open-mirror', url),
  /** 后端托管状态 / 重启（页面上「点此重试」用，永远不用用户去跑命令） */
  backend: {
    status: () => ipcRenderer.invoke('ts:backend:status'),
    restart: () => ipcRenderer.invoke('ts:backend:restart'),
    onStatus: (cb) => {
      const h = (_e, st) => {
        if (st && typeof st.base === 'string') apiBase = trimBase(st.base);
        try { cb(st); } catch { /* 页面自己的问题 */ }
      };
      ipcRenderer.on('ts:backend', h);
      return () => ipcRenderer.removeListener('ts:backend', h);
    },
  },
  /** tstory://asset/assets/avg/... （先本地 data/assets，再 CDN） */
  assetUrl: (rel) => `tstory://asset/${encodePath(rel)}`,
  /** tstory://audio/<sceneId>/<file>.wav */
  audioUrl: (sceneId, file) => `tstory://audio/${encodePath(sceneId)}/${encodePath(file)}`,
});
