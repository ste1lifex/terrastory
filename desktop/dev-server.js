'use strict';
/**
 * 泰拉故事 · 浏览器后备服务（零依赖）
 * ---------------------------------------------------------------
 * 用途：
 *   1. Electron 起不来时，仍能在浏览器里跑完整 UI（含演出模式）
 *   2. 开发时热改 web/ 直接刷新
 *
 * 跑：node desktop/dev-server.js   →  http://127.0.0.1:7862/
 *
 * 路由（与 Electron 主进程的 ipc 一一对应）：
 *   GET /api/boot                 目录 + 统计 + 进度
 *   GET /api/scene/<id>           章节正文 + 音频索引
 *   GET /api/media/<id>           演出数据 graph.lines
 *   GET /api/locator              character.json（立绘定位表）
 *   GET /api/audio/<id>/<file>    已生成的逐句 wav
 *   GET /asset/<rel>              演出图片：本地 data/assets 优先，回落 CDN
 *   GET /*                        web/ 静态文件
 */
const http = require('node:http');
const https = require('node:https');
const fs = require('node:fs');
const path = require('node:path');
const { URL } = require('node:url');

const ROOT = path.resolve(__dirname, '..');
const DATA = path.join(ROOT, 'data');
const LIB = path.join(DATA, 'library');
const WEB = path.join(ROOT, 'web');
const CDN = 'https://torappu.prts.wiki';
const PORT = Number(process.env.PORT || 7862);

const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json; charset=utf-8',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
  '.gif': 'image/gif', '.svg': 'image/svg+xml', '.mp3': 'audio/mpeg',
  '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.txt': 'text/plain; charset=utf-8',
  '.woff2': 'font/woff2',
};

const log = (...a) => console.log('[dev]', ...a);
const exists = (p) => { try { return fs.statSync(p).isFile(); } catch { return false; } };
const readJson = (p) => JSON.parse(fs.readFileSync(p, 'utf8'));

/* ---------------------------------------------------------------- 索引 */
let idx = { media: null, scenes: null, audio: null };

function mediaIndex() {
  if (idx.media) return idx.media;
  const dir = path.join(LIB, 'media');
  const map = new Map();
  let names = [];
  try { names = fs.readdirSync(dir); } catch { /* 未镜像 */ }
  for (const f of names) {
    if (!f.endsWith('.json')) continue;
    const stem = f.slice(0, -5);
    const cut = stem.lastIndexOf('.');
    map.set(cut > 0 ? stem.slice(0, cut) : stem, path.join(dir, f));
  }
  idx.media = map;
  return map;
}
function sceneIds() {
  if (idx.scenes) return idx.scenes;
  let names = [];
  try { names = fs.readdirSync(path.join(LIB, 'scene')); } catch { /* noop */ }
  idx.scenes = new Set(names.filter((f) => f.endsWith('.json')).map((f) => f.slice(0, -5)));
  return idx.scenes;
}
function audioIds() {
  if (idx.audio) return idx.audio;
  const dir = path.join(DATA, 'audio');
  let names = [];
  try { names = fs.readdirSync(dir); } catch { /* noop */ }
  const set = new Set();
  for (const d of names) if (exists(path.join(dir, d, 'index.json'))) set.add(d);
  idx.audio = set;
  return set;
}

function catalog() {
  const raw = readJson(path.join(LIB, 'catalog.json'));
  const media = mediaIndex(), scenes = sceneIds(), audio = audioIds();
  return raw.map((e) => ({
    id: e.id,
    title: e.title_zh || e.id,
    chapter: e.chapterTitle || '',
    category: e.categoryTitle || '',
    groupId: e.groupId || '',
    tag: e.tag || '',
    seq: e.sequencePosition,
    total: e.sequenceTotal,
    langs: e.availableLanguages || ['zh'],
    hasMedia: media.has(e.id),
    hasScene: scenes.has(e.id),
    hasAudio: audio.has(e.id),
  }));
}

function progressFile() { return path.join(ROOT, 'desktop', '.progress.json'); }
function readProgress() {
  try { return readJson(progressFile()); } catch { return { scenes: {} }; }
}

/* ---------------------------------------------------------------- 资源 */
let assetIdx = null;

function assetIndex() {
  if (assetIdx) return assetIdx;
  const base = path.join(DATA, 'assets');
  const exact = new Map();
  const byKey = new Map();
  let man = {};
  try { man = readJson(path.join(base, 'manifest.json')).assets || {}; } catch { /* 未镜像 */ }
  for (const [rel, info] of Object.entries(man)) {
    const add = (a) => { if (a) exact.set(String(a).toLowerCase(), rel); };
    add(rel);
    add('avg/' + rel);
    const key = String((info && info.key) || '').replace(/^\$/, '').toLowerCase();
    if (key && !byKey.has(key)) byKey.set(key, rel);
  }
  assetIdx = { exact, byKey, base, count: Object.keys(man).length };
  return assetIdx;
}

function relForms(rel) {
  const set = new Set();
  const add = (s) => { if (s) set.add(s); };
  add(rel);
  add(rel.replace(/^assets\//, ''));
  const noDyn = rel.replace(/^assets\/dyn\//, 'assets/');
  add(noDyn);
  add(noDyn.replace(/^assets\//, ''));
  for (const s of [...set]) {
    add(s.replace(/^audio\/sound_beta_2\/music\//, 'audio/music/'));
    add(s.replace(/^audio\/sound_beta_2\//, 'audio/'));
    add(s.replace(/^avg\//, ''));
    add(s.replace(/^assets\/avg\//, ''));
  }
  add(path.posix.basename(rel));
  return [...set];
}

function assetCandidates(rel) {
  const noAssets = rel.replace(/^assets\//, '');
  const noDyn = rel.replace(/^assets\/dyn\//, '');
  const set = new Set([
    rel, noAssets, noDyn,
    noAssets.replace(/^avg\//, ''), noDyn.replace(/^avg\//, ''),
    `dyn/${noAssets}`, `dyn/${noDyn}`,
    noDyn.replace(/^audio\/sound_beta_2\//, 'audio/'),
    noDyn.replace(/^audio\/sound_beta_2\/music\//, 'audio/music/'),
  ]);
  return [...set].filter(Boolean).map((p) => path.join(DATA, 'assets', p));
}

function findLocal(rel) {
  if (/\.(prefab|mat|asset|anim|controller|shader)$/i.test(rel)) return null;
  const idx = assetIndex();
  for (const form of relForms(rel)) {
    const hit = idx.exact.get(form.toLowerCase());
    if (hit) {
      const p = path.join(idx.base, hit);
      if (exists(p)) return p;
    }
  }
  const stem = path.posix.basename(rel).replace(/\.[^.]+$/, '').toLowerCase();
  const byKey = idx.byKey.get(stem);
  if (byKey) { const p = path.join(idx.base, byKey); if (exists(p)) return p; }
  for (const p of assetCandidates(rel)) if (exists(p)) return p;
  return null;
}

const memCache = new Map();   // url -> {type, buf, at}
const MEM_MAX = 160 * 1024 * 1024;
let memBytes = 0;

function fetchCdn(rel) {
  const urls = new Set([rel]);
  if (rel.includes('/backgrounds/')) urls.add(rel.replace('/backgrounds/', '/background/'));
  // 少数背景 CDN 只认全小写
  const cut = rel.lastIndexOf('/') + 1;
  const dir = rel.slice(0, cut), base = rel.slice(cut);
  if (base !== base.toLowerCase()) urls.add(dir + base.toLowerCase());
  return tryFetch([...urls], 0);
}

function tryFetch(urls, i) {
  return new Promise((resolve) => {
    if (i >= urls.length) return resolve(null);
    const url = `${CDN}/${urls[i]}`;
    const cached = memCache.get(url);
    if (cached) return resolve(cached);
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    // CDN 偶尔会发完响应头就把 body 卡住，卡住也要给浏览器一个答复
    const deadline = setTimeout(() => { finish(null); try { req.destroy(); } catch { /* noop */ } }, 30000);
    const req = https.get(url, { headers: { 'User-Agent': 'Mozilla/5.0 terrastory' }, timeout: 30000 }, (res) => {
      if (res.statusCode !== 200) {
        res.resume();
        clearTimeout(deadline);
        return tryFetch(urls, i + 1).then(finish);
      }
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        clearTimeout(deadline);
        const buf = Buffer.concat(chunks);
        const type = res.headers['content-type'] || 'application/octet-stream';
        if (memBytes + buf.length < MEM_MAX) {
          memCache.set(url, { buf, type });
          memBytes += buf.length;
        }
        finish({ buf, type });
      });
      res.on('error', () => { clearTimeout(deadline); finish(null); });
    });
    req.on('error', () => { clearTimeout(deadline); tryFetch(urls, i + 1).then(finish); });
    req.on('timeout', () => { try { req.destroy(); } catch { /* noop */ } });
  });
}

/* ---------------------------------------------------------------- 路由 */
function sendJson(res, obj, code) {
  const body = Buffer.from(JSON.stringify(obj));
  res.writeHead(code || 200, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': body.length });
  res.end(body);
}
function sendFile(res, p, cache) {
  const ext = path.extname(p).toLowerCase();
  const st = fs.statSync(p);
  res.writeHead(200, {
    'Content-Type': MIME[ext] || 'application/octet-stream',
    'Content-Length': st.size,
    'Cache-Control': cache || 'no-cache',
  });
  fs.createReadStream(p).pipe(res);
}
function notFound(res, msg) { sendJson(res, { ok: false, error: msg || 'not found' }, 404); }

async function handleApi(req, res, url) {
  const p = url.pathname;

  if (p === '/api/boot') {
    const cat = catalog();
    return sendJson(res, {
      mode: 'dev-server',
      media: true,
      assets: true,
      sfx: true,
      stats: {
        chapters: cat.length,
        scenes: sceneIds().size,
        media: mediaIndex().size,
        dubbed: audioIds().size,
        assets: assetIndex().count,
      },
      catalog: cat,
      progress: readProgress(),
      cdn: CDN,
    });
  }

  if (p === '/api/locator') {
    for (const c of [
      path.join(LIB, 'avg_character.json'),
      path.join(LIB, 'character_avg.json'),
      path.join(DATA, 'assets', 'avg', 'character.json'),
      path.join(DATA, 'assets', 'character.json'),
      path.join(ROOT, '_probe', 'scratch', 'prts_character.json'),
    ]) {
      if (exists(c)) return sendJson(res, { data: readJson(c), source: c });
    }
    const got = await fetchCdn('assets/avg/character.json');
    if (!got) return sendJson(res, { data: {}, source: 'none' });
    try {
      const data = JSON.parse(got.buf.toString('utf8'));
      return sendJson(res, { data, source: 'cdn' });
    } catch { return sendJson(res, { data: {}, source: 'bad-json' }); }
  }

  let m = p.match(/^\/api\/scene\/(.+)$/);
  if (m) {
    const id = decodeURIComponent(m[1]);
    const f = path.join(LIB, 'scene', `${id}.json`);
    if (!exists(f)) return sendJson(res, { ok: false, error: '章节未镜像' }, 404);
    const scene = readJson(f);
    const audioPath = path.join(DATA, 'audio', id, 'index.json');
    const audio = exists(audioPath) ? readJson(audioPath) : null;
    return sendJson(res, { ok: true, id, entry: null, lines: scene.lines || [], audio });
  }

  m = p.match(/^\/api\/media\/(.+)$/);
  if (m) {
    const id = decodeURIComponent(m[1]);
    const f = mediaIndex().get(id);
    if (!f) return sendJson(res, { ok: false, available: false, lines: [] });
    const d = readJson(f);
    return sendJson(res, { ok: true, available: true, lines: (d.graph && d.graph.lines) || [] });
  }

  m = p.match(/^\/api\/sfx\/(.+)$/);
  if (m) {
    const id = decodeURIComponent(m[1]);
    const f = path.join(LIB, 'sfx', `${id}.json`);
    if (!exists(f)) return sendJson(res, { ok: false, cues: [] });
    const d = readJson(f);
    return sendJson(res, { ok: true, cues: d.cues || [] });
  }

  m = p.match(/^\/api\/audio\/([^/]+)\/([^/]+)$/);
  if (m) {
    const sceneId = decodeURIComponent(m[1]);
    const file = decodeURIComponent(m[2]);
    const f = path.resolve(path.join(DATA, 'audio', sceneId), file);
    if (!f.startsWith(path.resolve(path.join(DATA, 'audio', sceneId))) || !exists(f)) return notFound(res, '没有这段音频');
    return sendFile(res, f, 'public, max-age=86400');
  }

  // 演出宿主页要的数据（sim-data.json / library/scene/<id>.json / story/<asset>.txt）
  m = p.match(/^\/data\/(.+)$/);
  if (m) {
    const rel = decodeURIComponent(m[1]);
    const f = path.resolve(path.join(DATA, rel));
    if (!f.startsWith(path.resolve(DATA)) || !exists(f)) return notFound(res, 'no data file');
    return sendFile(res, f, 'no-cache');
  }

  m = p.match(/^\/asset\/(.+)$/);
  if (m) {
    const rel = decodeURIComponent(m[1]);
    const local = findLocal(rel);
    if (local) return sendFile(res, local, 'public, max-age=86400');
    const got = await fetchCdn(rel);
    if (!got) return notFound(res, '资源缺失: ' + rel);
    res.writeHead(200, { 'Content-Type': got.type, 'Content-Length': got.buf.length, 'Cache-Control': 'public, max-age=86400' });
    return res.end(got.buf);
  }

  return notFound(res, 'unknown api');
}

function handleStatic(req, res, url) {
  let rel = decodeURIComponent(url.pathname);
  if (rel === '/' || rel === '') rel = '/index.html';
  const f = path.resolve(path.join(WEB, rel));
  if (f.startsWith(path.resolve(WEB)) && exists(f)) return sendFile(res, f, 'no-cache');
  // 演出引擎静态资源在 pipeline/oss（web/sim 只存改过的文件）
  if (rel.startsWith('/sim/')) {
    for (const base of [path.join(ROOT, 'pipeline', 'oss'), path.join(ROOT, '_probe', 'oss')]) {
      const q = path.resolve(path.join(base, rel.slice(5)));
      if (q.startsWith(path.resolve(base)) && exists(q)) return sendFile(res, q, 'no-cache');
    }
  }
  return notFound(res, 'no such file');
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
  Promise.resolve()
    .then(() => (/^\/(api|asset|data)\//.test(url.pathname)
      ? handleApi(req, res, url)
      : handleStatic(req, res, url)))
    .catch((e) => {
      log('处理失败', url.pathname, e.message);
      try { sendJson(res, { ok: false, error: e.message }, 500); } catch { /* noop */ }
    });
});

server.listen(PORT, '127.0.0.1', () => {
  log(`泰拉故事 dev server → http://127.0.0.1:${PORT}/`);
  log(`数据目录 ${DATA}`);
  log(`章节 ${sceneIds().size} · 演出 ${mediaIndex().size} · 配音 ${audioIds().size}`);
});
