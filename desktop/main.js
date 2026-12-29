'use strict';
/**
 * 泰拉故事 · 桌面版主进程
 * ---------------------------------------------------------------
 * 窗口用 file:// 直接加载 ../web/index.html（无构建、无 http 依赖）。
 * 渲染层需要的三样东西由这里提供：
 *   1. ipcMain 通道：目录 / 章节正文 / 演出数据 / 立绘定位表 / 阅读进度
 *   2. 自定义协议 tstory://asset/... ：先找本地 data/assets，找不到再代理 CDN
 *   3. 自定义协议 tstory://audio/... ：本地已生成的逐句配音 wav
 *
 * 跑：npm start            （普通窗口）
 *     npm run shoot        （无头式截图，写 docs/screenshots/）
 */
const electron = require('electron');
const { app, BrowserWindow, ipcMain, protocol, net, Menu, session } = electron;
if (!app || !protocol) {
  // 常见坑：环境里带了 ELECTRON_RUN_AS_NODE=1，electron 会退化成普通 node 跑 main.js。
  // 这里直接清掉这个变量重新拉起自己，用户无感。
  if (process.env.ELECTRON_RUN_AS_NODE) {
    const { spawn } = require('node:child_process');
    const env = { ...process.env };
    delete env.ELECTRON_RUN_AS_NODE;
    console.log('[main] 检测到 ELECTRON_RUN_AS_NODE，已剥离该变量重新启动');
    /* 关键：子进程不能 stdio:'inherit'。
     * 父进程紧接着 process.exit(0)，子进程会继承一个正在失效的控制台句柄，
     * Windows 上 Electron 随即以 V8 断点异常 0x80000003 硬崩（无任何输出）。
     * 用 'ignore' + unref()，并把 cwd 固定到应用目录（避免依赖调用方 cwd）。 */
    /* 输出写文件而不是继承控制台句柄：父进程一退出，继承来的控制台句柄就失效，
     * Windows 上 Electron 会以 V8 断点异常 0x80000003 硬崩且无任何输出。 */
    let out = 'ignore';
    try {
      const logDir = require('node:path').join(__dirname, '..', 'logs');
      require('node:fs').mkdirSync(logDir, { recursive: true });
      out = require('node:fs').openSync(require('node:path').join(logDir, 'electron-child.log'), 'a');
    } catch { /* 拿不到就退回 ignore */ }
    const child = spawn(process.execPath, [__dirname, ...process.argv.slice(2)], {
      /* cwd 必须是仓库根，不能是 desktop/：在 desktop 下启动 Electron 会硬崩
       * （V8 0x80000003，无输出）。app 路径仍然传绝对的 __dirname。 */
      env, cwd: require('node:path').join(__dirname, '..'), stdio: ['ignore', out, out], detached: true,
    });
    child.unref();
    process.exit(0);
  }
  console.error('[main] Electron 主进程没有正常初始化（app/protocol 缺失）。');
  process.exit(1);
}
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const fs = require('node:fs');
const http = require('node:http');
const nodeNet = require('node:net');
const { spawn, spawnSync } = require('node:child_process');
const fsp = fs.promises;

const ROOT = path.resolve(__dirname, '..');
const DATA = path.join(ROOT, 'data');
const { findPortrait } = require('./portrait-assets');
const LIB = path.join(DATA, 'library');
const WEB = path.join(ROOT, 'web');
const APP_ICON = path.join(WEB, process.platform === 'win32' ? 'terrastory-icon.ico' : 'terrastory-icon.png');
const SHOT_DIR = path.join(ROOT, 'docs', 'screenshots');
const CDN = 'https://torappu.prts.wiki';

const SHOOT = process.argv.includes('--shoot');
const KEEP_OPEN = process.argv.includes('--keep-open');
const AUTOTEST = process.argv.includes('--autotest');
/* --simtest：直接走「目录 → 选中章节 → 演出」这条真实入口，跑 PRTS 引擎并截图
 * --offline：同时把外网请求全部拦掉（断网验收） */
const SIMTEST = process.argv.includes('--simtest');
const OFFLINE = process.argv.includes('--offline');
const argOf = (k, d) => {
  const hit = process.argv.find((a) => a.startsWith(`--${k}=`));
  return hit ? hit.split('=').slice(1).join('=') : d;
};
const SIM_SCENE = argOf('scene', 'ak_activities_act53side_level_act53side_08_end');
const SIM_DRIVE = Number(argOf('drive', '10')) || 10;
const SIM_DWELL = Number(argOf('dwell', '900')) || 900;
/* --stageprobe：立绘/背景落地验收。
 *   --scene=<id> --tag=<名字> [--page=play|stage|both] [--shotdir=docs/screenshots]
 *   打开真实演出宿主页 → 预载完 → 点开始 → 截图 + 记录每张立绘 canvas
 *   「画出像素 / 画布被跨域污染(=线上图画成功) / 空白」以及资源请求状态码。 */
const STAGEPROBE = process.argv.includes('--stageprobe');
const PROBE_TAG = argOf('tag', 'probe');
const PROBE_PAGE = argOf('page', 'stage');
const PROBE_SHOTDIR = argOf('shotdir', path.join(ROOT, 'docs', 'screenshots'));
/* --frames=N：连拍 N 帧（间隔 --interval），用来验「静止画面不抖」 */
const FRAMES = Number(argOf('frames', '0')) || 0;
const FRAME_INTERVAL = Number(argOf('interval', '200')) || 200;
/* --autova：自动模式「等配音」验收。注入 tools/sim-auto-probe.js 量每句
 * 「配音时长 vs 实际停留时长」，跑够 --max=N 句就收工（--tag= 决定产物名，
 * --dlgaudio=0 可以关掉引擎桥，量「修前」行为做对照） */
const AUTOVA = process.argv.includes('--autova');
const AUTOVA_MAX = Number(argOf('max', '20')) || 20;
const AUTOVA_TAG = argOf('tag', 'auto');
/* --simui：播放控制条验收（进度/回退/倍速/快进/快捷键）。
 * 注入 tools/sim-ui-test.js 逐相位驱动，截图 + 指纹 + 像素对比都写进 logs/simui-<tag>.json */
const SIMUI = process.argv.includes('--simui');
/* --simlog：把渲染进程 console 转发到主进程（调试演出/立绘资源 404 时用） */
const SIMLOG = process.argv.includes('--simlog');
const SIMUI_TAG = argOf('tag', 'ui');
/* --ui=<search|gen|fail>：桌面端「后端自启 + 索引自建」实拍验收。
 *   search：删掉索引后冷启动 → 构建进度 → 自动刷新出结果
 *   gen   ：选章 → 改音色 → 生成 5 句 → 成功
 *   fail  ：后端起不来时的应用内提示 + 重试按钮
 *   截图写 docs/screenshots/backend/，结论写 logs/ui-<tag>.json */
const UI_PROBE = argOf('ui', '');
let uiProbeRan = false;
/* 自动化验收模式（截图 / 演出引擎 / 控制条 …）直接进 index.html，不走首启判断，
 * 否则数据被临时藏起来跑验收时会先落到 setup 页，测试脚本找不到自己的 DOM。 */
const TEST_MODE = SHOOT || AUTOTEST || SIMTEST || FRAMES || AUTOVA || SIMUI
  || STAGEPROBE || !!UI_PROBE;
/* 首启准备页 / 后端起不来时的本地兜底页（都不弹系统对话框） */
const SETUP_HTML = path.join(WEB, 'setup.html');
const BROKEN_HTML = path.join(WEB, 'broken.html');
const SIMUI_PHASES = (argOf('plan', 'ref,seek,rate,typing,ff,keys,autoseek,bar') || '')
  .split(',').map((s) => s.trim()).filter(Boolean);
const blockedRequests = [];
let simtestRan = false;
let framesRan = false;
let autovaRan = false;
let simuiRan = false;
let stageprobeRan = false;
const AUTOTEST_SECONDS = Number((process.argv.find((a) => a.startsWith('--seconds=')) || '').split('=')[1]) || 90;
const AUTOTEST_CUE = Number((process.argv.find((a) => a.startsWith('--cue=')) || '').split('=')[1]) || 0;
/** 截图用的默认章节：TO-8 行动后（背景 / 立绘 / CG 齐全） */
const SCENE_ID = 'ak_activities_act53side_level_act53side_08_end';
/** 阅读截图用章节：GT-1 行动前（五语齐全 + 有已生成配音） */
const READ_SCENE = 'ak_obt_guide_beg_0_welcome_to_guide';
/** 第五张（act53 的文本模式）：TO-8 行动前，已生成配音 */
const DUB_SCENE = 'ak_activities_act53side_level_act53side_08_beg';

const MIME = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
  '.webp': 'image/webp', '.gif': 'image/gif', '.svg': 'image/svg+xml',
  '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.m4a': 'audio/mp4',
  '.json': 'application/json; charset=utf-8', '.txt': 'text/plain; charset=utf-8',
  /* 演出宿主页是 tstory://web/sim/host.html，必须给对的 document 类型 */
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.woff2': 'font/woff2', '.ttf': 'font/ttf',
};

const log = (...a) => console.log('[main]', ...a);

// 演出模式要自动播逐句配音 / BGM，不能被 Chromium 的「需要用户手势」策略挡住
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');

// ------------------------------------------------------------------ 档案缓存
const fileCache = new Map();   // path -> parsed json
const idCache = { library: null, audio: null, catalog: null };

function readJson(p) {
  if (fileCache.has(p)) return fileCache.get(p);
  const v = JSON.parse(fs.readFileSync(p, 'utf8'));
  fileCache.set(p, v);
  return v;
}

const libraryIndex = require('./library-index');
function chapterFiles() {
  if (!idCache.library) idCache.library = libraryIndex.snapshot(DATA);
  return idCache.library;
}
function mediaIndex() { return chapterFiles().media; }
function sceneIds() { return chapterFiles().scenes; }

const audioIndex = require('./audio-index');
function audioIds() {
  if (!idCache.audio) idCache.audio = audioIndex.snapshot(DATA);
  return idCache.audio;
}

// 旧目录未记录首发时间。按组补齐发行快照中的时间，既不联网也不覆盖用户目录。
function publicationTimes(rows) {
  const dates = new Map();
  const valid = t => Number.isInteger(t) && t >= 1546300800 && t < 4102444800;
  for (const row of rows) {
    if (valid(row.publishedAt)) dates.set(row.groupId, row.publishedAt);
  }
  if (rows.some(e => (e.categoryTitle === '活动剧情' || e.categoryTitle === '故事集') && !dates.has(e.groupId))) {
    try {
      const data = fs.readFileSync(path.join(ROOT, 'terrastory', 'catalog-lite.json.gz'));
      const raw = require('node:zlib').gunzipSync(data, { maxOutputLength: 12 * 1024 * 1024 });
      for (const row of JSON.parse(raw.toString('utf8')).rows) {
        if (valid(row.publishedAt) && !dates.has(row.groupId)) dates.set(row.groupId, row.publishedAt);
      }
    } catch { /* 无快照的源码版仍可按目录顺序查看。 */ }
  }
  return dates;
}

function catalog() {
  if (idCache.catalog) return idCache.catalog;
  const raw = readJson(path.join(LIB, 'catalog.json'));
  const published = publicationTimes(raw);
  const media = mediaIndex();
  const scenes = sceneIds();
  const audio = audioIds();
  const out = raw.map((e, catalogOrder) => ({
    id: e.id,
    title: e.title_zh || e.id,
    chapter: e.chapterTitle || '',
    chapterEn: e.chapterTitle_en || '',
    category: e.categoryTitle || '',
    groupId: e.groupId || '',
    publishedAt: published.get(e.groupId) || 0,
    catalogOrder,
    tag: e.tag || '',
    seq: e.sequencePosition,
    total: e.sequenceTotal,
    langs: e.availableLanguages || ['zh'],
    hasMedia: media.has(e.id) && !e.id.startsWith('is_'),
    hasScene: scenes.has(e.id),
    hasAudio: audio.has(e.id),
    audioStatus: audio.get(e.id) || null,
  }));
  idCache.catalog = out;
  return out;
}

function catalogById() {
  if (!idCache.byId) {
    const m = new Map();
    for (const e of catalog()) m.set(e.id, e);
    idCache.byId = m;
  }
  return idCache.byId;
}

function stats() {
  // 有 manifest 就信它，别每次开机都 stat 五千个文件
  const idx = assetIndexMap();
  let files = idx.count, bytes = 0;
  if (!files) {
    const base = path.join(DATA, 'assets');
    const walk = (dir, depth) => {
      if (depth > 3) return;
      let ents = [];
      try { ents = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
      for (const e of ents) {
        const p = path.join(dir, e.name);
        if (e.isDirectory()) walk(p, depth + 1);
        else { files += 1; try { bytes += fs.statSync(p).size; } catch { /* noop */ } }
      }
    };
    walk(base, 0);
  } else {
    try { bytes = readJson(path.join(DATA, 'assets', 'manifest.json')).total_bytes || 0; } catch { /* noop */ }
  }
  return {
    chapters: catalog().length,
    scenes: sceneIds().size,
    media: catalog().filter((e) => e.hasMedia).length,
    dubbed: audioIds().size,
    assets: files,
    assetsMB: +(bytes / 1048576).toFixed(1),
  };
}

// ------------------------------------------------------------------ 立绘定位表
/** character.json 的位置：优先本地（将来 pipeline 拉下来），再试 CDN 并缓存到 userData */
async function loadLocator() {
  if (idCache.locator) return idCache.locator;
  const cands = [
    path.join(LIB, 'avg_character.json'),
    path.join(LIB, 'character_avg.json'),
    path.join(DATA, 'assets', 'avg', 'character.json'),
    path.join(DATA, 'assets', 'character.json'),
    path.join(ROOT, '_probe', 'scratch', 'prts_character.json'),
    path.join(app.getPath('userData'), 'character.json'),
  ];
  let data = null, source = '';
  for (const p of cands) {
    try { data = readJson(p); source = p; break; } catch { /* 下一个 */ }
  }
  if (!data) {
    log('character.json 本地没有，从 CDN 拉…');
    try {
      const res = await net.fetch(`${CDN}/assets/avg/character.json`, { headers: { 'User-Agent': 'Mozilla/5.0 terrastory' } });
      if (res.ok) {
        const txt = await res.text();
        data = JSON.parse(txt);
        source = 'cdn';
        try { fs.writeFileSync(path.join(app.getPath('userData'), 'character.json'), txt); } catch { /* noop */ }
      }
    } catch (e) { log('character.json 拉取失败', e.message); }
  }
  idCache.locator = { data: data || {}, source };
  return idCache.locator;
}

// ------------------------------------------------------------------ 资源协议
/**
 * 资产解析顺序（data/assets/manifest.json 是权威索引）：
 *   1. manifest 里 url/path/key 的多种别名（大小写不敏感）-> data/assets/<path>
 *   2. 直接按目录布局猜（background/ images/ characters/($N 或平铺) audio/...）
 *   3. CDN（背景名再试一次全小写，个别背景只认小写）
 * 找不到就 404，渲染层自己静默跳过——act53side 有 5 个上游确实没有的素材。
 */
let assetIndex = null;

function assetIndexMap() {
  if (assetIndex) return assetIndex;
  const base = path.join(DATA, 'assets');
  const exact = new Map();      // 小写别名 -> 相对路径
  const byKey = new Map();      // 资源 key（去掉 $）-> 相对路径
  let man = {};
  try { man = readJson(path.join(base, 'manifest.json')).assets || {}; } catch { /* 还没镜像 */ }
  for (const [rel, info] of Object.entries(man)) {
    const add = (a) => { if (a) exact.set(String(a).toLowerCase(), rel); };
    add(rel);
    add('avg/' + rel);
    const key = String((info && info.key) || '').replace(/^\$/, '').toLowerCase();
    if (key && !byKey.has(key)) byKey.set(key, rel);
  }
  assetIndex = { exact, byKey, base, manifest: man, count: Object.keys(man).length };
  return assetIndex;
}

/** 把请求路径展开成几种可能的 manifest 别名 */
function relForms(rel) {
  const set = new Set();
  const add = (s) => { if (s) set.add(s); };
  add(rel);
  const noAssets = rel.replace(/^assets\//, '');
  add(noAssets);
  const noDyn = rel.replace(/^assets\/dyn\//, 'assets/');
  add(noDyn);
  add(noDyn.replace(/^assets\//, ''));
  for (const s of [...set]) {
    // 演出数据里的音频路径带 sound_beta_2 前缀，本地镜像没有这一层
    add(s.replace(/^audio\/sound_beta_2\/music\//, 'audio/music/'));
    add(s.replace(/^audio\/sound_beta_2\//, 'audio/'));
    add(s.replace(/^avg\//, ''));
    add(s.replace(/^assets\/avg\//, ''));
  }
  add(path.posix.basename(rel));
  return [...set];
}

const ASSET_ROOTS = (rel) => {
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
};

function findLocal(rel) {
  const portrait = findPortrait(ROOT, rel);
  if (portrait !== undefined) return portrait;
  // .prefab 这类 Unity 资源没有静态图/音，别去 CDN 白跑
  if (/\.(prefab|mat|asset|anim|controller|shader)$/i.test(rel)) return null;
  const idx = assetIndexMap();
  for (const form of relForms(rel)) {
    const hit = idx.exact.get(form.toLowerCase());
    if (hit) {
      const p = path.join(idx.base, hit);
      try { if (fs.statSync(p).isFile()) return p; } catch { /* 索引里有但盘上没了 */ }
    }
  }
  // key 兜底（manifest 的 key 字段是脚本名）
  const stem = path.posix.basename(rel).replace(/\.[^.]+$/, '').toLowerCase();
  const byKey = idx.byKey.get(stem);
  if (byKey) {
    const p = path.join(idx.base, byKey);
    try { if (fs.statSync(p).isFile()) return p; } catch { /* noop */ }
  }
  // 目录布局兜底
  for (const p of ASSET_ROOTS(rel)) {
    try { if (fs.statSync(p).isFile()) return p; } catch { /* next */ }
  }
  return null;
}

/* 单个本地文件的响应。
 *
 * 媒体元素（HTMLAudioElement）判断时长 / 能不能 seek 全靠 HTTP 语义：
 *   - 没有 Content-Length → Chromium 当成「长度未知的流」，WAV 的 duration 会报 Infinity
 *   - 没有 Accept-Ranges / 不响应 Range → 不能 seek，进度条和 duration 都拿不到
 * 所以这里把 Content-Length、Accept-Ranges、206 Partial Content + Content-Range 补齐。
 * （请求头里的 Range 由 Electron 的 protocol.handle 原样给到，见 registerProtocol） */
function fileResponse(p, req) {
  let stat;
  try { stat = fs.statSync(p); } catch { stat = null; }
  if (!stat || !stat.isFile()) {
    return new Response('not found', { status: 404, headers: { 'Content-Type': 'text/plain' } });
  }
  const size = stat.size;
  const headers = {
    'Content-Type': MIME[path.extname(p).toLowerCase()] || 'application/octet-stream',
    'Cache-Control': 'no-cache',
    // tstory://web 的宿主页要 fetch tstory://local / tstory://asset 的数据，跨 host 走 CORS
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Expose-Headers': 'Content-Length, Content-Range, Accept-Ranges',
    'Accept-Ranges': 'bytes',
  };

  const rawRange = req && req.headers
    ? (req.headers.get ? req.headers.get('Range') : req.headers.Range)
    : null;
  const m = rawRange ? /^bytes=(\d*)-(\d*)$/.exec(String(rawRange).trim()) : null;
  if (m && (m[1] !== '' || m[2] !== '')) {
    let start, end;
    if (m[1] === '') {                    // bytes=-N：最后 N 字节
      start = Math.max(0, size - (Number(m[2]) || 0));
      end = size - 1;
    } else {
      start = Number(m[1]);
      end = m[2] === '' ? size - 1 : Math.min(Number(m[2]), size - 1);
    }
    if (!Number.isFinite(start) || !Number.isFinite(end) || start > end || start >= size) {
      return new Response('range not satisfiable', {
        status: 416,
        headers: { ...headers, 'Content-Range': `bytes */${size}` },
      });
    }
    const buf = fs.readFileSync(p).subarray(start, end + 1);
    return new Response(buf, {
      status: 206,
      headers: {
        ...headers,
        'Content-Length': String(end - start + 1),
        'Content-Range': `bytes ${start}-${end}/${size}`,
      },
    });
  }

  const body = fs.readFileSync(p);
  return new Response(body, {
    status: 200,
    headers: { ...headers, 'Content-Length': String(size) },
  });
}

async function cdnResponse(rel) {
  const urls = new Set([rel]);
  // 演出数据里背景目录是 backgrounds/，CDN 上是 background/
  if (rel.includes('/backgrounds/')) urls.add(rel.replace('/backgrounds/', '/background/'));
  // 少数背景 CDN 只认全小写（如 53_g16_sunnyday_L1）
  const cut = rel.lastIndexOf('/') + 1;
  const dir = rel.slice(0, cut), base = rel.slice(cut);
  if (base !== base.toLowerCase()) urls.add(dir + base.toLowerCase());
  for (const u of urls) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 25000);
    try {
      const res = await net.fetch(`${CDN}/${u}`, {
        headers: { 'User-Agent': 'Mozilla/5.0 terrastory' },
        signal: ctl.signal,
      });
      if (res.ok) return res;
      if (res.status !== 404 && res.status !== 403) log('CDN', res.status, u);
    } catch (e) { log('CDN 失败', u, e.message); } finally { clearTimeout(timer); }
  }
  return new Response('not found', { status: 404, headers: { 'Content-Type': 'text/plain' } });
}

function safeJoin(base, rel) {
  const p = path.resolve(base, rel);
  return p.startsWith(path.resolve(base)) ? p : null;
}

protocol.registerSchemesAsPrivileged([{
  scheme: 'tstory',
  privileges: { standard: true, secure: true, supportFetchAPI: true, stream: true, bypassCSP: true },
}]);

function registerProtocol() {
  protocol.handle('tstory', async (req) => {
    let url;
    try { url = new URL(req.url); } catch { return new Response('bad url', { status: 400 }); }
    const host = url.hostname;
    const rel = decodeURIComponent(url.pathname).replace(/^\/+/, '');
    if (host === 'audio') {
      // tstory://audio/<sceneId>/<file>
      const p = safeJoin(path.join(DATA, 'audio'), rel);
      if (p && path.basename(p) === 'index.json') {
        const index = audioIndex.read(path.dirname(p));
        if (!index) return new Response('no index', { status: 404 });
        return new Response(JSON.stringify(index), { headers: {
          'Content-Type': 'application/json', 'Cache-Control': 'no-store', 'Access-Control-Allow-Origin': '*',
        } });
      }
      if (p && fs.existsSync(p)) return fileResponse(p, req);
      return new Response('no audio', { status: 404 });
    }
    if (host === 'web') {
      // tstory://web/<rel> → 渲染层目录（演出宿主页 web/sim/*）
      const p = safeJoin(WEB, rel);
      if (p && fs.existsSync(p)) return fileResponse(p, req);
      // 引擎静态资源（css/jquery/preloadjs/toolbox/ui/fonts）在 pipeline/oss，
      // web/sim 只放「改过的」文件，避免 8.9MB 字体入库两份
      if (rel.startsWith('sim/')) {
        const q = safeJoin(path.join(ROOT, 'pipeline', 'oss'), rel.slice(4));
        if (q && fs.existsSync(q)) return fileResponse(q, req);
        const q2 = safeJoin(path.join(ROOT, '_probe', 'oss'), rel.slice(4));
        if (q2 && fs.existsSync(q2)) return fileResponse(q2, req);
      }
      return new Response('not found', { status: 404 });
    }
    if (host === 'local') {
      const p = safeJoin(DATA, rel);
      if (p && fs.existsSync(p)) return fileResponse(p, req);
      // sim-data.json 是生成物：优先 data/sim（构建时复制），退回 _probe/oss
      if (rel === 'sim/sim-data.json') {
        for (const cand of [path.join(DATA, 'sim', 'sim-data.json'),
          path.join(ROOT, '_probe', 'oss', 'sim-data.json')]) {
          if (fs.existsSync(cand)) return fileResponse(cand, req);
        }
      }
      return new Response('not found', { status: 404 });
    }
    // 默认：资源
    const local = findLocal(rel);
    if (local) return fileResponse(local, req);
    return cdnResponse(rel);
  });
}

// ------------------------------------------------------------------ 进度
let progressCache = null;
function progressPath() { return path.join(app.getPath('userData'), 'progress.json'); }
async function loadProgress() {
  if (progressCache) return progressCache;
  try {
    progressCache = JSON.parse(await fsp.readFile(progressPath(), 'utf8'));
  } catch { progressCache = { scenes: {} }; }
  if (!progressCache.scenes) progressCache.scenes = {};
  return progressCache;
}
let progressTimer = null;
function saveProgressSoon() {
  clearTimeout(progressTimer);
  progressTimer = setTimeout(flushProgress, 400);
}

function flushProgress() {
  if (!progressTimer || !progressCache) return;
  clearTimeout(progressTimer);
  progressTimer = null;
  try {
    fs.mkdirSync(path.dirname(progressPath()), { recursive: true });
    const file = progressPath();
    fs.writeFileSync(file + '.tmp', JSON.stringify(progressCache, null, 1), 'utf8');
    fs.renameSync(file + '.tmp', file);
  } catch (e) { log('进度写入失败', e.message); }
}

// ------------------------------------------------------------------ IPC
function registerIpc() {
  ipcMain.handle('ts:boot', async () => {
    // 首次下载前留在启动画面，入口由 decideEntry 决定。
    if (!fs.existsSync(path.join(LIB, 'catalog.json'))) return { needsSetup: true };
    // 从准备页回来时，后台可能刚刚写好了新的正文、演出、配音与资源清单。
    fileCache.clear();
    for (const key of Object.keys(idCache)) idCache[key] = null;
    assetIndex = null;
    return {
      mode: 'electron',
      root: ROOT,
      textOnly: !fs.existsSync(path.join(DATA, 'voices', '_npc.wav')),
      canDownload: true,
      version: app.getVersion(),
      electron: process.versions.electron,
      chrome: process.versions.chrome,
      stats: stats(),
      catalog: catalog(),
      progress: await loadProgress(),
      // 只有打开旧演出引擎才需要立绘定位表，离线读正文不等 CDN。
      locatorSource: idCache.locator?.source || '',
      cdn: CDN,
    };
  });

  ipcMain.handle('ts:scene', async (_e, id) => {
    const p = path.join(LIB, 'scene', `${id}.json`);
    if (!fs.existsSync(p)) return { ok: false, error: '这个章节没有镜像正文' };
    const scene = readJson(p);
    const audio = audioIndex.read(path.join(DATA, 'audio', id));
    return {
      ok: true,
      id,
      entry: catalogById().get(id) || null,
      sourceProvider: scene.sourceProvider || null,
      lines: scene.lines || [],
      audio,
    };
  });

  ipcMain.handle('ts:media', async (_e, id) => {
    const f = mediaIndex().get(id);
    if (!f) return { ok: false, available: false, lines: [] };
    try {
      const d = readJson(f);
      return { ok: true, available: true, lines: (d.graph && d.graph.lines) || [] };
    } catch (e) {
      return { ok: false, available: false, lines: [], error: e.message };
    }
  });

  // 音效表：data/library/sfx/<sceneId>.json（at = graph.lines 下标）
  ipcMain.handle('ts:sfx', async (_e, id) => {
    const f = path.join(LIB, 'sfx', `${id}.json`);
    if (!fs.existsSync(f)) return { ok: false, cues: [] };
    try {
      const d = readJson(f);
      return { ok: true, cues: d.cues || [] };
    } catch (e) {
      return { ok: false, cues: [], error: e.message };
    }
  });

  ipcMain.handle('ts:locator', async () => loadLocator());

  // 渲染层请求整页跳转（演出宿主页 tstory://，返回目录 file://）
  ipcMain.handle('ts:nav', async (_e, url) => {
    if (typeof url !== 'string' || !/^(tstory|file):\/\//.test(url)) return false;
    log('[nav]', url.slice(0, 120));
    await win.loadURL(url);
    return true;
  });

  ipcMain.handle('ts:progress:all', async () => loadProgress());
  ipcMain.handle('ts:progress:get', async (_e, id) => (await loadProgress()).scenes[id] || null);
  ipcMain.handle('ts:progress:set', async (_e, id, val) => {
    const p = await loadProgress();
    p.scenes[id] = { ...(val || {}), at: Date.now() };
    saveProgressSoon();
    return true;
  });
}

// ================================================================ 后端托管
/* Electron 启动时自己把 uvicorn 拉起来 —— 用户永远不用跑命令。
 *   端口：net 探测一个空闲端口，只监听 127.0.0.1
 *   解释器：--python= > TS_PYTHON > 项目约定 GLM 环境 > 仓库 .venv > PATH 的 python
 *   就绪：轮询 /api/health（默认 60s，GLM 环境第一次 import 较慢）
 *   退出：before-quit / will-quit / process.exit 时 taskkill /T /F 杀整棵进程树
 *   失败：state=failed + error，渲染层显示「后端启动失败：… 点此重试」并可由
 *        IPC 触发 restartBackend()（换端口也不影响页面，见 preload 的 apiBase()）
 */
const PY_GLM_DEFAULT = 'F:\\commuting\\envs\\glm\\Scripts\\python.exe';
const BACKEND_TIMEOUT_MS = Number(
  argOf('backend-timeout', process.env.TS_BACKEND_TIMEOUT_MS || '60000')
) || 60000;
const BACKEND = {
  state: 'idle',      // idle | starting | ready | failed | stopped
  base: '',
  port: 0,
  python: '',
  pid: null,
  child: null,
  error: null,
  errorLog: [],
  startedAt: 0,
  readyAt: 0,
  health: null,
  log: [],
  attempts: [],
};
let backendStarting = null;

function backendLog(line) {
  const s = String(line == null ? '' : line).replace(/\s+$/, '');
  if (!s) return;
  BACKEND.log.push(s);
  if (BACKEND.log.length > 400) BACKEND.log = BACKEND.log.slice(-400);
  log('[backend]', s);
}

/* 解释器优先级：显式指定 > 项目约定环境 > 回退 PATH。
 * TS_PYTHON_STRICT=1 时不回落（验收「Python 缺失」失败态用）。 */
function pythonCandidates() {
  const out = [];
  const add = (p, label) => {
    const v = String(p || '').trim();
    if (!v) return;
    if (out.some((x) => x.path.toLowerCase() === v.toLowerCase())) return;
    out.push({ path: v, label });
  };
  add(argOf('python', ''), '--python=');
  add(process.env.TS_PYTHON, 'TS_PYTHON');
  if (!process.env.TS_PYTHON_STRICT) {
    add(PY_GLM_DEFAULT, '项目约定 GLM 环境');
    add(path.join(ROOT, '.venv', 'Scripts', 'python.exe'), '仓库 .venv');
    add('python', 'PATH: python');
    add('python3', 'PATH: python3');
  }
  return out;
}

function backendEnv() {
  const env = { ...process.env };
  env.PYTHONIOENCODING = 'utf-8';
  env.PYTHONUNBUFFERED = '1';
  env.PYTHONPATH = ROOT;
  delete env.ELECTRON_RUN_AS_NODE;
  if (!env.HF_MODULES_CACHE) env.HF_MODULES_CACHE = path.join(ROOT, '_cache', 'hf_modules');
  if (!env.HF_HOME) env.HF_HOME = path.join(ROOT, '_cache', 'hf');
  return env;
}

function pickFreePort() {
  return new Promise((resolve, reject) => {
    const srv = nodeNet.createServer();
    srv.unref();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const p = srv.address().port;
      srv.close(() => resolve(p));
    });
  });
}

function probeHealth(base, timeout) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    let req;
    try {
      req = http.get(`${base}/api/health`, { timeout: timeout || 1500 }, (res) => {
        let buf = '';
        res.setEncoding('utf8');
        res.on('data', (c) => { buf += c; if (buf.length > 400000) buf = buf.slice(0, 400000); });
        res.on('end', () => {
          if (res.statusCode !== 200) return finish({ ok: false, status: res.statusCode });
          try { finish({ ok: true, data: JSON.parse(buf) }); } catch { finish({ ok: false, status: res.statusCode }); }
        });
      });
      req.on('timeout', () => { try { req.destroy(); } catch { /* 忽略 */ } finish({ ok: false, timeout: true }); });
      req.on('error', (e) => finish({ ok: false, error: (e && e.code) || (e && e.message) }));
    } catch (e) {
      finish({ ok: false, error: e.message });
    }
  });
}

function backendErrorDetail() {
  // 只留子进程自己打的行（我们自己的 [try]/[fail]/[exit] 标记不算），最多两条
  const lines = BACKEND.log.filter(
    (l) => !/^\[(try|fail|failed|exit|spawn-error|ready|backend)\]/i.test(l)
  );
  return lines.slice(-2);
}

function backendSnapshot() {
  return {
    state: BACKEND.state,
    base: BACKEND.base,
    port: BACKEND.port,
    python: BACKEND.python,
    pid: BACKEND.pid,
    error: BACKEND.error,
    errorLog: BACKEND.error ? backendErrorDetail() : [],
    startedAt: BACKEND.startedAt || null,
    readyAt: BACKEND.readyAt || null,
    health: BACKEND.health,
    attempts: BACKEND.attempts,
  };
}

function writeBackendStatusFile() {
  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(
      path.join(ROOT, 'logs', 'backend-status.json'),
      JSON.stringify({ ...backendSnapshot(), logTail: BACKEND.log.slice(-40), at: new Date().toISOString() }, null, 1),
      'utf8'
    );
  } catch { /* logs/ 不可写就算了 */ }
}

function notifyBackend() {
  const st = backendSnapshot();
  writeBackendStatusFile();
  for (const w of BrowserWindow.getAllWindows()) {
    try { w.webContents.send('ts:backend', st); } catch { /* 窗口可能正在销毁 */ }
  }
  return st;
}

function summarizeHealth(h) {
  if (!h || typeof h !== 'object') return null;
  return {
    scenes: h.scenes,
    media: h.media,
    voices: h.voices,
    audioChapters: h.audioChapters,
    search: h.search || null,
  };
}

function killChild(child) {
  return new Promise((resolve) => {
    if (!child || child.exitCode !== null || child.signalCode) { resolve(); return; }
    const pid = child.pid;
    let settled = false;
    const done = () => { if (!settled) { settled = true; resolve(); } };
    child.once('exit', () => setTimeout(done, 80));
    try { child.kill(); } catch { /* 忽略 */ }
    if (process.platform === 'win32' && pid) {
      try { spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true }); } catch { /* 忽略 */ }
    }
    setTimeout(done, 3000);
  });
}

/** 同步杀进程树 —— 只在退出路径上调（before-quit / exit），不能等 promise。 */
function stopBackendSync() {
  const child = BACKEND.child;
  const pid = BACKEND.pid;
  BACKEND.child = null;
  BACKEND.pid = null;
  if (pid) {
    try {
      if (process.platform === 'win32') {
        spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
      } else {
        try { process.kill(-pid, 'SIGKILL'); } catch { /* 不是进程组长 */ }
      }
    } catch { /* 忽略 */ }
  }
  if (child) { try { child.kill(); } catch { /* 忽略 */ } }
  if (BACKEND.state === 'ready' || BACKEND.state === 'starting') {
    BACKEND.state = 'stopped';
    BACKEND.base = '';
    log('[backend] 已停止');
  }
}

async function stopBackend() {
  if (backendStarting) { try { await backendStarting; } catch { /* 忽略 */ } }
  const child = BACKEND.child;
  BACKEND.child = null;
  BACKEND.pid = null;
  if (child) await killChild(child);
  BACKEND.base = '';
  BACKEND.health = null;
  if (BACKEND.state !== 'failed') BACKEND.state = 'stopped';
  notifyBackend();
}

/** 启动后端；可重入（并发调用共用同一个 promise）。失败不抛，返回 failed 状态。 */
function startBackend(opts) {
  if (backendStarting) return backendStarting;
  const options = opts || {};
  BACKEND.state = 'starting';
  BACKEND.base = '';
  BACKEND.error = null;
  BACKEND.errorLog = [];
  BACKEND.health = null;
  BACKEND.startedAt = Date.now();
  BACKEND.readyAt = 0;
  BACKEND.log = [];
  BACKEND.attempts = [];
  notifyBackend();

  backendStarting = (async () => {
    const timeoutMs = Number(options.timeoutMs) || BACKEND_TIMEOUT_MS;
    const deadline = Date.now() + timeoutMs;
    const cands = pythonCandidates();
    if (!cands.length) {
      BACKEND.state = 'failed';
      BACKEND.error = '没有可用的 Python 解释器（可用 TS_PYTHON 或 --python= 指定）';
      return notifyBackend();
    }
    let port = Number(options.port) || 0;
    if (!port) {
      try { port = await pickFreePort(); } catch (e) {
        BACKEND.state = 'failed';
        BACKEND.error = `找不到空闲端口：${e.message}`;
        return notifyBackend();
      }
    }
    let lastErr = '';
    for (const cand of cands) {
      if (Date.now() >= deadline) { lastErr = lastErr || '启动超时'; break; }
      BACKEND.python = cand.path;
      const args = [
        '-u', '-m', 'uvicorn', 'app:app',
        '--host', '127.0.0.1', '--port', String(port), '--log-level', 'warning',
      ];
      backendLog(`[try] ${cand.label} → ${cand.path} ${args.join(' ')}`);
      let child;
      try {
        child = spawn(cand.path, args, {
          cwd: ROOT,
          env: backendEnv(),
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true,
        });
      } catch (e) {
        lastErr = `${cand.label}（${cand.path}）无法启动：${e.message}`;
        BACKEND.attempts.push({ python: cand.path, label: cand.label, error: lastErr });
        continue;
      }
      BACKEND.child = child;
      BACKEND.pid = child.pid || null;
      let exited = null;
      child.stdout.setEncoding('utf8');
      child.stderr.setEncoding('utf8');
      const onData = (s) => String(s).split(/\r?\n/).forEach((l) => { if (l.trim()) backendLog(l); });
      child.stdout.on('data', onData);
      child.stderr.on('data', onData);
      child.on('error', (e) => {
        exited = { code: null, error: e.message };
        backendLog(`[spawn-error] ${e.message}`);
      });
      child.on('exit', (code, signal) => {
        exited = { code, signal };
        backendLog(`[exit] code=${code} signal=${signal}`);
      });
      const base = `http://127.0.0.1:${port}`;
      while (Date.now() < deadline) {
        const r = await probeHealth(base, 1200);
        if (r.ok) {
          BACKEND.state = 'ready';
          BACKEND.base = base;
          BACKEND.port = port;
          BACKEND.health = summarizeHealth(r.data);
          BACKEND.readyAt = Date.now();
          BACKEND.error = null;
          BACKEND.errorLog = [];
          backendLog(`[ready] ${base}（${cand.label}，${((Date.now() - BACKEND.startedAt) / 1000).toFixed(1)}s）`);
          log('[backend] health', JSON.stringify(BACKEND.health));
          return notifyBackend();
        }
        if (exited) break;
        await sleep(400);
      }
      const why = exited
        ? (exited.error ? `无法执行：${exited.error}` : `进程已退出（code ${exited.code}${exited.signal ? ' / ' + exited.signal : ''}）`)
        : 'health 探测超时';
      lastErr = `${cand.label}（${cand.path}）${why}`;
      BACKEND.attempts.push({
        python: cand.path,
        label: cand.label,
        error: lastErr,
        log: BACKEND.log.slice(-6),
      });
      backendLog(`[fail] ${lastErr}`);
      await killChild(child);
      BACKEND.child = null;
      BACKEND.pid = null;
      try { port = await pickFreePort(); } catch { /* 沿用原端口 */ }
    }
    BACKEND.state = 'failed';
    BACKEND.base = '';
    BACKEND.error = lastErr || '后端启动失败';
    BACKEND.errorLog = BACKEND.log.slice(-8);
    backendLog(`[failed] ${BACKEND.error}`);
    return notifyBackend();
  })();

  const p = backendStarting;
  p.finally(() => { if (backendStarting === p) backendStarting = null; });
  return p;
}

async function restartBackend() {
  log('[backend] 渲染层请求重启');
  await stopBackend();
  BACKEND.port = 0;   // 重新挑端口（换端口页面不用重载，apiBase() 走 IPC 取实时值）
  return startBackend({ port: 0, timeoutMs: BACKEND_TIMEOUT_MS });
}

function registerBackendIpc() {
  ipcMain.handle('ts:open-mirror', async (event, url) => {
    if (event.sender !== win?.webContents || event.senderFrame !== win.webContents.mainFrame ||
        typeof url !== 'string' || !/^https:\/\/pan\.quark\.cn\/s\/[a-zA-Z0-9_-]+(?:\?pwd=[a-zA-Z0-9]+)?$/.test(url)) return;
    await electron.shell.openExternal(url);
  });
  ipcMain.handle('ts:backend:status', async () => backendSnapshot());
  ipcMain.handle('ts:api:base', async () => BACKEND.base || '');
  ipcMain.handle('ts:backend:restart', async () => {
    log('[backend] 界面点了「重试」');
    await restartBackend();
    return backendSnapshot();
  });
}

/* 便携包（TerraStory.exe）通过环境变量把「包体检」结果交给这里：
 *   TS_DEPS_MISSING 非空  → 分片没解压全 / 缺依赖：launcher 不会起 uvicorn，
 *                            Electron 直接显示 broken.html，别干等 60 秒超时
 *   TS_PACK_COMPLETE=0    → 分片不完整，同上
 * 源码模式（npm start）两个变量都没有，走正常首启判断。 */
const PACK_DEPS_MISSING = String(process.env.TS_DEPS_MISSING || '').trim();
const PACK_COMPLETE = String(process.env.TS_PACK_COMPLETE || '').trim();
/* launcher 已经试过后端且失败时会给这个（此时没有 TS_BACKEND_URL）：
 * 直接进 broken.html，别让 Electron 再白等 60 秒重启一次。 */
const PACK_BACKEND_ERROR = String(process.env.TS_BACKEND_ERROR || '').trim();

// ------------------------------------------------------------------ 入口判断
/* 启动时先问后端 /api/setup/status：
 *   canBrowse=true → 直接浏览已保存的目录，缺少的章节可单独下载
 *   没有目录 → 首次使用页
 *   后端没起来  → 加载 web/broken.html（纯静态兜底，说明多半是分片没解压全）
 * 准备完成点「进入」是 setup 页自己 loadFile('index.html')，不重启窗口。 */
function httpJson(url, timeout) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    let req;
    try {
      req = http.get(url, { timeout: timeout || 5000 }, (res) => {
        let buf = '';
        res.setEncoding('utf8');
        res.on('data', (c) => { buf += c; if (buf.length > 800000) buf = buf.slice(0, 800000); });
        res.on('end', () => {
          if (res.statusCode !== 200) return finish({ ok: false, status: res.statusCode });
          try { finish({ ok: true, data: JSON.parse(buf) }); } catch { finish({ ok: false, status: res.statusCode }); }
        });
      });
      req.on('timeout', () => { try { req.destroy(); } catch { /* 忽略 */ } finish({ ok: false, timeout: true }); });
      req.on('error', (e) => finish({ ok: false, error: (e && e.code) || (e && e.message) }));
    } catch (e) {
      finish({ ok: false, error: e.message });
    }
  });
}

async function showBroken(snap) {
  const err = String((snap && snap.error) || '后端没有就绪').slice(0, 300);
  const py = String((snap && snap.python) || '').slice(0, 200);
  log('[setup] 后端不可用，加载 broken.html：', err);
  try {
    await win.loadFile(BROKEN_HTML, {
      query: { error: err, python: py, api: (snap && snap.base) || '' },
    });
  } catch (e) {
    log('[setup] broken.html 加载失败', e.message);
  }
}

/* 加载准备页时把后端地址写进 query：preload 的 --ts-api-base 是窗口创建时固定
 * 的，后端在窗口创建之后才起来，换页时它可能还是空串；页面优先读 ?api=，
 * 不依赖事件时序（浏览器直开 setup.html 时同源，不需要这个参数）。 */
function loadSetupPage() {
  return win.loadFile(SETUP_HTML, { query: { api: BACKEND.base || '' } });
}

async function decideEntry(snap) {
  if (!win) return;
  if (!snap || snap.state !== 'ready' || !snap.base) return showBroken(snap);
  let r = await httpJson(snap.base + '/api/setup/status?light=1', 6000);
  if (!r.ok && (r.timeout || r.error)) r = await httpJson(snap.base + '/api/setup/status?light=1', 6000);
  if (r.ok && r.data && typeof r.data.ready === 'boolean') {
    if (r.data.canBrowse ?? r.data.canRead ?? r.data.ready) {
      log('[setup] 剧情目录已就绪，直接进主界面');
      return;
    }
    const missing = (r.data.items || []).filter((i) => !i.ready).map((i) => i.key);
    log('[setup] 还缺：', missing.join(',') || '?', '→ 加载准备页');
    try {
      if (r.data.running) await loadSetupPage();
      else await win.loadFile(path.join(WEB, 'welcome.html'), { query: { api: BACKEND.base || '' } });
      // 首次启动的占位目录仍在等后端，后退到它会一直停在启动画面。
      const history = win.webContents.navigationHistory;
      if (history.getActiveIndex() === 1 && history.getEntryAtIndex(0)?.url === pathToFileURL(path.join(WEB, 'index.html')).href) {
        history.removeEntryAtIndex(0);
      }
    } catch (e) {
      log('[setup] 启动页面加载失败', e.message);
      await showBroken(snap);
    }
    return;
  }
  if (r.status === 404) {
    // 老后端没有 /api/setup/*：别把能用的应用挡在 broken 页
    log('[setup] 后端没有 /api/setup/status（旧版本？），直接进主界面');
    return;
  }
  return showBroken({ ...snap, error: (snap && snap.error) || '读取准备状态失败' });
}

// ------------------------------------------------------------------ 窗口
let win = null;

function createWindow() {
  win = new BrowserWindow({
    width: SHOOT || SIMTEST ? 1600 : 1480,
    height: SHOOT || SIMTEST ? 1000 : 940,
    minWidth: 1024,
    minHeight: 680,
    backgroundColor: '#0d0d0f',
    icon: APP_ICON,
    show: false,
    autoHideMenuBar: true,
    title: '泰拉故事 · TERRA STORY',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      spellcheck: false,
      backgroundThrottling: false,
      /* 后端 base URL 通过 argv 交给 preload → window.tsApiBase
       * （页面里的后续更新走 preload 的 apiBase() 实时取值，见 preload.js） */
      additionalArguments: [`--ts-api-base=${BACKEND.base || ''}`],
    },
  });

  Menu.setApplicationMenu(null);
  win.loadFile(path.join(WEB, 'index.html'));

  win.once('ready-to-show', () => {
    win.show();
    if (SHOOT) { win.setPosition(40, 40); }
  });
  /* 兜底：首启判断可能在首次 paint 之前就换页，ready-to-show 偶尔不触发；
   * 3 秒后还没显示就直接显示，绝不让用户面对一个「点了没反应」的黑屏。 */
  setTimeout(() => {
    try { if (win && !win.isVisible()) win.show(); } catch { /* 已关闭 */ }
  }, 3000);

  /* 换页后把最新后端状态再发一次：preload 的 ts:backend 监听在新文档里才有，
   * 后端就绪事件可能发生在换页之前，不发这一下页面会以为后端地址是空串。 */
  win.webContents.on('did-finish-load', () => {
    try { win.webContents.send('ts:backend', backendSnapshot()); } catch { /* 忽略 */ }
  });

  // 快捷键：F12 devtools / Ctrl+R 重载 / Ctrl+Shift+I
  if (SIMLOG) {
    win.webContents.on('console-message', (e, level, message) => {
      log('[renderer:' + level + ']', message);
    });
  }
  // Windows 鼠标侧键使用同一份页面历史，保留网页的离开确认。
  win.on('app-command', (event, command) => {
    const history = win.webContents.navigationHistory;
    if (command === 'browser-backward' && history.canGoBack()) {
      event.preventDefault();
      history.goBack();
    } else if (command === 'browser-forward' && history.canGoForward()) {
      event.preventDefault();
      history.goForward();
    }
  });
  win.webContents.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown') return;
    if (input.key === 'F12') { win.webContents.toggleDevTools(); e.preventDefault(); }
    if (input.control && input.key.toLowerCase() === 'r') { win.webContents.reload(); e.preventDefault(); }
    // Ctrl+Alt+P 快速打开下载管理。已经在当前页时保留任务与选择。
    if (input.control && input.alt && input.key.toLowerCase() === 'p') {
      e.preventDefault();
      if (!/\/setup\.html(?:$|[?#])/.test(win.webContents.getURL())) {
        loadSetupPage().catch((err) => log('[setup] 打开下载管理失败', err.message));
      }
    }
  });

  win.webContents.on('did-finish-load', () => {
    if (SHOOT) shootAll().catch((e) => { log('截图失败', e.stack || e); app.exit(1); });
    else if (AUTOTEST) runAutotest().catch((e) => { log('自测失败', e.stack || e); app.exit(1); });
    else if (SIMTEST && !simtestRan) { simtestRan = true; runSimtest().catch((e) => { log('演出引擎自测失败', e.stack || e); app.exit(1); }); }
    else if (FRAMES && !framesRan) { framesRan = true; runFrames().catch((e) => { log('连拍失败', e.stack || e); app.exit(1); }); }
    else if (AUTOVA && !autovaRan) { autovaRan = true; runAutoVoice().catch((e) => { log('自动模式验收失败', e.stack || e); app.exit(1); }); }
    else if (SIMUI && !simuiRan) { simuiRan = true; runSimUi().catch((e) => { log('控制条验收失败', e.stack || e); app.exit(1); }); }
    else if (STAGEPROBE && !stageprobeRan) { stageprobeRan = true; runStageProbe().catch((e) => { log('立绘验收失败', e.stack || e); app.exit(1); }); }
    else if (UI_PROBE && !uiProbeRan) { uiProbeRan = true; runUiProbe().catch((e) => { log('[ui] 验收失败', e.stack || e); app.exit(1); }); }
  });

  // 别让页面自己跳走
  win.webContents.on('will-navigate', (e, url) => {
    // 目录页在 file://，演出宿主页在 tstory://web/sim/host.html
    if (!/^(file|tstory):\/\//.test(url)) e.preventDefault();
  });

  win.on('closed', () => { log('[win] 窗口已关闭'); win = null; });
}

// ------------------------------------------------------------------ 截图
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function snap(name, waitMs) {
  await sleep(waitMs || 900);
  const img = await win.webContents.capturePage();
  const size = img.getSize();
  fs.mkdirSync(SHOT_DIR, { recursive: true });
  fs.writeFileSync(path.join(SHOT_DIR, name), img.toPNG());
  log('截图', name, `${size.width}x${size.height}`);
}

/* 写到指定目录（--ui 验收用 docs/screenshots/backend/） */
async function snapInto(dir, name, waitMs) {
  await sleep(waitMs || 900);
  const img = await win.webContents.capturePage();
  const size = img.getSize();
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, name);
  fs.writeFileSync(file, img.toPNG());
  log('截图', path.relative(ROOT, file), `${size.width}x${size.height}`);
}

async function shootAll() {
  const wc = win.webContents;
  const run = async (spec) => {
    const code = `window.__tsShoot(${JSON.stringify(spec)})`;
    try {
      const r = await wc.executeJavaScript(code, true);
      if (r && r !== 'ok') log('shoot 返回', r);
    } catch (e) { log('shoot 执行失败', e.message); }
  };

  await sleep(1400);
  await run({ kind: 'catalog' });
  await snap('01-catalog.png', 1200);

  await run({ kind: 'catalog-sections', target: 'cat-0' });
  await snap('01b-catalog-sections.png', 900);

  await run({ kind: 'reader', id: READ_SCENE, line: 2, dual: 'en' });
  await snap('02-reader.png', 1600);

  await run({ kind: 'stage', id: SCENE_ID, cue: 66 });
  await snap('03-stage.png', 2000);

  await run({ kind: 'stage', id: SCENE_ID, cue: 201 });
  await snap('04-stage-cg.png', 2000);

  await run({ kind: 'reader', id: DUB_SCENE, line: 2, dual: null });
  await snap('05-reader-act53.png', 1400);

  log('截图完成 ->', SHOT_DIR);
  if (!KEEP_OPEN) { await sleep(200); app.quit(); }
}

// ------------------------------------------------------------------ 演出引擎自测（PRTS ScenarioSimulator）
async function evalJs(code) {
  try { return await win.webContents.executeJavaScript(code, true); } catch (e) { return null; }
}

async function waitForJs(expr, timeoutMs, label) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if (await evalJs(expr)) return true;
    await sleep(300);
  }
  log(`[simtest] 等待超时：${label}`);
  return false;
}

function installOfflineGate() {
  session.defaultSession.webRequest.onBeforeRequest((details, cb) => {
    const u = details.url || '';
    if (/^(file|tstory|data|blob|devtools|chrome-extension):/.test(u)
      || u.startsWith('http://127.0.0.1') || u.startsWith('http://localhost')) {
      return cb({});
    }
    blockedRequests.push(u);
    log('[simtest] BLOCK', u);
    return cb({ cancel: true });
  });
}

// ------------------------------------------------------------------ 静止画面抖动 + 清晰度自测
function diffBitmaps(a, b) {
  const A = a.toBitmap(), B = b.toBitmap();
  const n = Math.min(A.length, B.length);
  let changed = 0, maxDelta = 0, sum = 0;
  for (let i = 0; i < n; i += 4) {
    const d = Math.max(Math.abs(A[i] - B[i]), Math.abs(A[i + 1] - B[i + 1]), Math.abs(A[i + 2] - B[i + 2]));
    if (d > 2) changed++;
    if (d > maxDelta) maxDelta = d;
    sum += d;
  }
  // 找变化像素的包围盒，方便判断「动的是哪一块」
  const W = a.getSize().width;
  let x0 = 1e9, y0 = 1e9, x1 = -1, y1 = -1;
  for (let i = 0; i < n; i += 4) {
    const d = Math.max(Math.abs(A[i] - B[i]), Math.abs(A[i + 1] - B[i + 1]), Math.abs(A[i + 2] - B[i + 2]));
    if (d <= 2) continue;
    const x = (i / 4) % W, y = Math.floor((i / 4) / W);
    if (x < x0) x0 = x; if (x > x1) x1 = x;
    if (y < y0) y0 = y; if (y > y1) y1 = y;
  }
  const box = x1 >= 0 ? `${x0},${y0} ${x1 - x0 + 1}x${y1 - y0 + 1}` : 'none';
  return { changed, px: n / 4, maxDelta, meanAbs: +(sum / (n / 4)).toFixed(3), box };
}

/** 边缘能量：梯度幅值均值，越锐利越大 */
function sharpness(img) {
  const { width: w, height: h } = img.getSize();
  const B = img.toBitmap();
  let sum = 0, n = 0;
  for (let y = 1; y < h - 1; y += 1) {
    for (let x = 1; x < w - 1; x += 1) {
      const i = (y * w + x) * 4;
      const gx = Math.abs(B[i] - B[i + 4]);
      const gy = Math.abs(B[i] - B[i + w * 4]);
      sum += Math.max(gx, gy); n++;
    }
  }
  return +(sum / Math.max(1, n)).toFixed(3);
}

async function runFrames() {
  const tag = argOf('tag', 'frames');
  await sleep(1500);
  /* 逐帧比对默认关掉调试 HUD（它每 400ms 刷新会污染画面）；--hud=1 可恢复 */
  const extras = { hud: argOf('hud', '0') };
  const hq = argOf('hq', ''); if (hq !== '') extras.hq = hq;
  const shake = argOf('shake', ''); if (shake !== '') extras.shake = shake;
  await evalJs(`window.__tsOpenStage(${JSON.stringify(SIM_SCENE)}, ${JSON.stringify(extras)})`, true);
  const t0 = Date.now();
  while (Date.now() - t0 < 30000 && !String(win.webContents.getURL()).includes('/sim/host.html')) await sleep(250);
  await waitForJs('!!window.__SIM_READY__', 30000, '__SIM_READY__');
  log('[frames] at', win.webContents.getURL());

  // 引擎自带的计数器（宿主页注入）
  const fit = await evalJs('JSON.stringify(window.__SIM_FIT__ || null)');
  log('[frames] fit counter:', fit);

  if (argOf('start', '1') === '1') {
    // 等「单击开始剧情回顾」提示出现（preload 完成后才绑 click）
    await waitForJs(`/单击开始|单击将重新开始/.test(((document.getElementById('dialog_output')||{}).textContent)||'')`,
      90000, 'start-prompt');
    await evalJs(`(function(){var c=document.getElementById('sys_clicker'); if(c) c.click();})()`, true);
    /* 等打字机停下来：文本连续 1.2s 不变 = 这一句画完了，再截才有意义 */
    const t1 = Date.now();
    let last = '', stableSince = Date.now();
    while (Date.now() - t1 < 30000) {
      const cur = await evalJs(`((document.getElementById('dialog_output')||{}).textContent||'')`);
      if (cur !== last) { last = cur; stableSince = Date.now(); }
      else if (Date.now() - stableSince > 1600 && cur) break;
      await sleep(250);
    }
    await sleep(800);
    log('[frames] dialog now:', String(last).slice(0, 60));
  }

    const outDir = path.join(SHOT_DIR, '..', '..', 'logs', 'frames');
  const shots = [];
  for (let i = 0; i < FRAMES; i++) {
    const img = await win.webContents.capturePage();
    shots.push(img);
    fs.writeFileSync(path.join(outDir, `${tag}-f${i}.png`), img.toPNG());
    if (i) {
      const d = diffBitmaps(shots[i - 1], img);
      log(`[frames] ${i - 1}->${i} changed ${d.changed}/${d.px} px (${(d.changed / d.px * 100).toFixed(3)}%) maxDelta ${d.maxDelta} mean ${d.meanAbs} box ${d.box}`);
    }
    await sleep(FRAME_INTERVAL);
  }

  // 版式/画布几何（A/B 对比用）
  const geo = await evalJs(`JSON.stringify({
    stage: (function(){var r=document.getElementById('sim_stage').getBoundingClientRect();
      return {x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)};})(),
    canvases: Array.prototype.map.call(document.querySelectorAll('#sys_char canvas'), function(c){
      return {aw:c.width, ah:c.height, sw:c.style.width, sh:c.style.height, l:c.style.left, t:c.style.top};}),
    hq: window.__SIM_HQ__ || null
  })`);
  log('[frames] geometry:', geo);

  // 立绘清晰度：固定矩形裁一块（默认取右侧立绘头部）
  /* 裁剪区跟着立绘画布走（getBoundingClientRect 是 CSS px，capturePage 的 rect 也是），
     避免不同 run 里立绘位置/缩放略有差异导致裁到背景 */
  let rect = { x: 100, y: 140, width: 420, height: 420 };
  const rectInfo = await evalJs(`(function(){
    var cs = document.querySelectorAll('#sys_char canvas');
    if (!cs.length) return null;
    var r = cs[cs.length - 1].getBoundingClientRect();
    var w = Math.max(160, Math.min(460, Math.round(r.width * 0.42)));
    var x = Math.round(r.x + r.width * 0.30), y = Math.round(r.y + r.height * 0.10);
    x = Math.max(0, Math.min(innerWidth - w, x));
    y = Math.max(0, Math.min(innerHeight - w, y));
    return { x: x, y: y, width: w, height: w, vw: innerWidth, vh: innerHeight };
  })()`);
  if (rectInfo) rect = rectInfo;
  log('[frames] crop rect:', JSON.stringify(rect));

  async function cropNow(name) {
    const img = await win.webContents.capturePage(rect);
    fs.writeFileSync(path.join(outDir, `${tag}-${name}.png`), img.toPNG());
    return img;
  }
  const hqShot = await cropNow('crop-hq');
  log('[frames] crop sharpness (hq):', sharpness(hqShot), `(${rect.width}x${rect.height} @${rect.x},${rect.y})`);

  // 同一帧状态下切到引擎原版绘制，再切回，用于给 before/after 对比图
  const off = await evalJs('window.__SIM_AB__ ? window.__SIM_AB__(false) : null');
  log('[frames] ab off:', JSON.stringify(off));
  await sleep(700);
  const lo = await cropNow('crop-legacy');
  log('[frames] crop sharpness (legacy):', sharpness(lo));
  await evalJs('window.__SIM_AB__ ? window.__SIM_AB__(true) : null');
  await sleep(700);
  const back = await cropNow('crop-hq2');
  log('[frames] crop sharpness (hq again):', sharpness(back));
  log('[frames] hq vs legacy diff:', JSON.stringify(diffBitmaps(hqShot, lo)));
  log('[frames] hq vs hq2 diff:', JSON.stringify(diffBitmaps(hqShot, back)));

  const fit2 = await evalJs('JSON.stringify(window.__SIM_FIT__ || null)');
  log('[frames] fit counter after:', fit2);
  log('[frames] done');
  await sleep(200);
  app.quit();
}


/* 音频传输层探测：自定义协议的响应头 / Range / 媒体元素原生 duration
 * （Bug「HUD 显示 Infinity」的验收点：Content-Length + Accept-Ranges + 206 + 有限 duration） */
async function probeAudioTransport(scene) {
  const code = `(async function(){
    var base = window.__SIM_AUDIO_BASE__ || '/audio/';
    var scene = ${JSON.stringify(scene)};
    var out = { base: base };
    var idx = await (await fetch(base + encodeURI(scene) + '/index.json', { cache: 'no-cache' })).json();
    var item = (idx.items || [])[0] || {};
    var url = base + encodeURI(scene) + '/' + item.file;
    out.url = url;
    out.fileBytes = item.bytes || null;
    try {
      var r1 = await fetch(url);
      out.get = { status: r1.status, contentLength: r1.headers.get('content-length'),
        acceptRanges: r1.headers.get('accept-ranges'), contentType: r1.headers.get('content-type') };
      var b1 = await r1.arrayBuffer();
      out.get.bytes = b1.byteLength;
    } catch (e) { out.getErr = String(e); }
    try {
      var r2 = await fetch(url, { headers: { Range: 'bytes=0-99' } });
      out.range = { status: r2.status, contentLength: r2.headers.get('content-length'),
        contentRange: r2.headers.get('content-range'), acceptRanges: r2.headers.get('accept-ranges') };
      var b2 = await r2.arrayBuffer();
      out.range.bytes = b2.byteLength;
    } catch (e) { out.rangeErr = String(e); }
    out.duration = await new Promise(function (res) {
      var a = new Audio(url);
      var fin = function (v) { try { a.removeAttribute('src'); a.load(); } catch (e) { } res(v); };
      a.addEventListener('loadedmetadata', function () {
        fin({ native: String(a.duration), seekable: a.seekable.length ? String(a.seekable.end(0)) : 'none' });
      });
      a.addEventListener('error', function () { fin({ error: (a.error && a.error.code) || 'unknown' }); });
      setTimeout(function () { fin({ timeout: String(a.duration) }); }, 8000);
    });
    return JSON.stringify(out);
  })()`;
  const raw = await evalJs(code);
  log('[autova] 音频传输探测:', raw);
  try { return raw ? JSON.parse(raw) : null; } catch (e) { return null; }
}

/* 数一数页面元素上挂了几个 click 监听（CDP：DOMDebugger.getEventListeners）。
 * 宿主页「window.onload 被触发两次 → complete() 跑两遍」的坑就是靠它确认的。 */
async function countClickListeners(selectors) {
  const out = {};
  const dbg = win.webContents.debugger;
  let attached = false;
  try {
    attached = dbg.isAttached();
    if (!attached) dbg.attach('1.3');
    for (const sel of selectors) {
      try {
        const ev = await dbg.sendCommand('Runtime.evaluate', { expression: `document.querySelector(${JSON.stringify(sel)})` });
        const oid = ev && ev.result && ev.result.objectId;
        if (!oid) { out[sel] = 'no-element'; continue; }
        const r = await dbg.sendCommand('DOMDebugger.getEventListeners', { objectId: oid, depth: 1 });
        const ls = (r && r.listeners) || [];
        out[sel] = { total: ls.length, click: ls.filter((l) => l.type === 'click').length };
      } catch (e) { out[sel] = 'err:' + e.message; }
    }
  } catch (e) {
    out.__err = e.message;
  } finally {
    try { if (!attached) dbg.detach(); } catch (e) { /* noop */ }
  }
  return out;
}

// ------------------------------------------------------------------ 自动模式「等配音」验收
function logAutovaRow(r) {
  log(`[autova] #${r.k} i=${r.i}${r.hit ? '' : ' MISS'} dur=${r.dur}s` +
    ` 文本="${String(r.text || '').slice(0, 18)}"` +
    ` 停留=${r.dwellMs == null ? '-' : (r.dwellMs / 1000).toFixed(2) + 's'}` +
    ` jump=${r.jumpMs == null ? '-' : (r.jumpMs / 1000).toFixed(2) + 's'}` +
    (r.rate && r.rate !== 1
      ? ` rate=${r.rate}x 该播=${r.wallDurMs == null ? '-' : (r.wallDurMs / 1000).toFixed(2) + 's'}` +
        ` jumpRate=${r.jumpMsRate == null ? '-' : (r.jumpMsRate / 1000).toFixed(2) + 's'}`
      : '') +
    ` 源进度=${r.audioAtAdvMs == null ? '-' : (r.audioAtAdvMs / 1000).toFixed(2) + 's'}` +
    `/${r.dur == null ? '-' : r.dur}s` +
    ` txtAtAdv=${r.txtAtAdvMs == null ? '-' : Math.round(r.txtAtAdvMs)}ms` +
    ` native=${r.nativeDur} eff=${r.effDur}`);
}

/* 直接打开演出宿主页 → 注入 tools/sim-auto-probe.js → 点引擎自己的「自动」按钮
 * → 逐句收集「配音时长 / 引擎排的等待 / 实际停留 / 原生 duration」。
 * 只测量，不改引擎：探针包的是 window.txt_next 与 window.timer.create（都是引擎自己的全局）。 */
async function runAutoVoice() {
  const tag = AUTOVA_TAG;  const dlgaudio = argOf('dlgaudio', '1');
  const q = new URLSearchParams();
  q.set('scene', SIM_SCENE);
  q.set('back', '');
  q.set('hud', argOf('hud', '1'));
  q.set('autova', '1');
  q.set('sentences', String(AUTOVA_MAX));
  q.set('rate', argOf('rate', '1'));
  if (dlgaudio === '0') q.set('dlgaudio', '0');
  const url = `tstory://web/sim/host.html?${q.toString()}`;
  log(`[autova] tag=${tag} max=${AUTOVA_MAX} dlgaudio=${dlgaudio}`);
  log('[autova] url', url);
  await sleep(1200);

  try { await win.loadURL(url); } catch (e) { log('[autova] loadURL 报错（继续）', e.message); }
  await waitForJs('!!window.__SIM_READY__', 60000, 'SIM_READY');
  await waitForJs('!!(window.__SIM_VOICE__ && window.__SIM_VOICE__.state) && window.__SIM_VOICE__.state.ready', 60000, 'voice-index');
  const pre = await waitForJs(`/资源加载完毕|单击开始|部分数据预载入异常/.test((document.getElementById("dialog_output")||{}).textContent||"")`,
    120000, 'preload-done');
  log('[autova] preload prompt =', pre, '|',
    await evalJs('(document.getElementById("dialog_output")||{}).textContent||""'));

  const probeSrc = fs.readFileSync(path.join(__dirname, 'tools', 'sim-auto-probe.js'), 'utf8');
  await evalJs(probeSrc);
  const probeOk = await evalJs('!!window.__SIM_AUTOPROBE__');
  log('[autova] probe installed =', probeOk);
  if (!probeOk) throw new Error('探针没装上');

  const transport = await probeAudioTransport(SIM_SCENE);
  log('[autova] transport-ok =', !!transport);

  // 预载完成引擎才会把 stats.click 置 true，这之后「自动」按钮才有效
  await waitForJs('!!(window.system && window.system.stats && window.system.stats.click)', 120000, 'stats.click');

  // 事件监听计数：宿主页把 window.onload 手动补了一次，如果浏览器自己的 load 事件
  // 后来又触发，complete() 会跑两遍 —— #button_auto 上就会挂两个 click 监听，
  // 点一下「开」立刻又被第二个监听关掉。这里用 CDP 数一遍留证。
  const listeners = await countClickListeners(['#button_auto', '#sys_clicker', '#button_reset']);
  log('[autova] click listeners:', JSON.stringify(listeners));
  log('[autova] auto before click =', await evalJs('!!(window.system && system.stats.auto)'));

  // 点引擎自己的「自动」按钮：它会顺手 fun_setting("pre") + txt_next()，剧情从这里开跑
  const clicked = await evalJs(`(function(){var b=document.getElementById('button_auto'); if(!b) return 'no-button'; b.click(); return 'ok';})()`);
  const diag = `JSON.stringify((function(){
    var s=window.system||{}, t=window.timer, P=window.__SIM_AUTOPROBE__||{};
    return {auto:!!(s.stats&&s.stats.auto), click:!!(s.stats&&s.stats.click),
      reset:!!(s.stats&&s.stats.reset), idx:s.txt?s.txt.index:null, max:s.txt?s.txt.max:null,
      timers: t ? Object.keys(t.list||{}) : null,
      dlg:((document.getElementById('dialog_output')||{}).textContent||'').slice(0,40),
      stops:P.autoStops||0, setLog:P.autoSetLog||[], stack:P.autoStopStack||null};})())`;
  log('[autova] click button_auto =', clicked);
  log('[autova] diag@click   =', await evalJs(diag));
  await sleep(1200);
  log('[autova] diag@+1.2s   =', await evalJs(diag));
  if (clicked !== 'ok') throw new Error('没找到 #button_auto');

  // 自动没开起来（宿主页 bug）就退回到等价状态，保证测量还能继续；报告里会留 fallbackAuto
  if (await evalJs('!!(window.system && system.stats.auto)') !== true) {
    const fb = await evalJs('window.__SIM_AUTOPROBE__.startAuto()');
    log('[autova] 自动按钮没生效，走兜底 startAuto ->', fb,
      '| auto =', await evalJs('!!(window.system && system.stats.auto)'));
  }

  const t0 = Date.now();
  const deadline = t0 + 15 * 60 * 1000;
  let lastRows = 0, hudShot = false;
  const samples = [];

  while (Date.now() < deadline) {
    const raw = await evalJs('window.__SIM_AUTOPROBE__ ? JSON.stringify(window.__SIM_AUTOPROBE__.summary()) : null');
    let s = null;
    try { s = raw ? JSON.parse(raw) : null; } catch (e) { s = null; }
    if (!s) { await sleep(500); continue; }

    for (let k = lastRows; k < s.rows.length; k++) {
      const r = s.rows[k];
      /* 行是「命中瞬间」就 push 的，dwell/jump 要等这一句被推进之后才填；
       * 最后一行还没推进就先别打，等下一行出现或者收尾时补打 */
      if (k === s.rows.length - 1 && r.dwellMs == null) break;
      logAutovaRow(r);
      lastRows = k + 1;
    }

    // 播放中截一张 HUD（验收点：duration 不是 Infinity）+ 记一份引擎侧现场
    if (!hudShot && s.rows.length >= 1) {
      const pnRaw = await evalJs('JSON.stringify(window.__SIM_AUTOPROBE__.probeNow())');
      let pn = null;
      try { pn = pnRaw ? JSON.parse(pnRaw) : null; } catch (e) { }
      if (pn && pn.hasDialogAudio && pn.paused === false && pn.dialogAudioCur > 0.2) {
        samples.push(pn);
        log('[autova] engine-side while playing:', JSON.stringify(pn));
        const boxRaw = await evalJs(`(function(){var h=document.getElementById('sim_voice_hud');
          if(!h) return null; var r=h.getBoundingClientRect();
          return JSON.stringify({x:Math.max(0,Math.round(r.x)-8), y:Math.max(0,Math.round(r.y)-8),
            width:Math.round(r.width)+16, height:Math.round(r.height)+16, text:h.textContent});})()`);
        if (boxRaw) {
          const b = JSON.parse(boxRaw);
          try {
            const img = await win.webContents.capturePage({ x: b.x, y: b.y, width: b.width, height: b.height });
            fs.mkdirSync(SHOT_DIR, { recursive: true });
            fs.writeFileSync(path.join(SHOT_DIR, `14-sim-autova-${tag}-hud.png`), img.toPNG());
            log('[autova] HUD 截图 rect=', b.x, b.y, b.width, b.height, '| 文本:', JSON.stringify(b.text));
          } catch (e) { log('[autova] HUD 截图失败', e.message); }
        }
        hudShot = true;
      }
    }

    if (s.finished || s.rows.length >= AUTOVA_MAX) break;
    await sleep(400);
  }

  // 停止自动（探针可能已经点了 fun_auto_stop）
  await evalJs(`(function(){try{if(typeof fun_auto_stop==='function') fun_auto_stop();}catch(e){}})()`);
  await sleep(600);

  const finalRaw = await evalJs('window.__SIM_AUTOPROBE__ ? JSON.stringify(window.__SIM_AUTOPROBE__.summary()) : null');
  let final = null;
  try { final = finalRaw ? JSON.parse(finalRaw) : null; } catch (e) { }
  if (!final) throw new Error('探针汇总读取失败');

  // 界面元素可见性（Bug 3 的验收：全屏 / 报错必须 display:none）
  const uiRaw = await evalJs(`JSON.stringify((function(){
    var ids=['button_fullscreen','button_report','button_playback','button_playback_all','button_auto','button_reset','button_voice'];
    var out={};
    ids.forEach(function(id){ var e=document.getElementById(id);
      if(!e){ out[id]=null; return; }
      var s=getComputedStyle(e), r=e.getBoundingClientRect();
      out[id]={display:s.display, visibility:s.visibility, opacity:s.opacity,
        rects:e.getClientRects().length, w:Math.round(r.width), h:Math.round(r.height)}; });
    return out;})())`);
  log('[autova] buttons:', uiRaw);

  await snap(`14-sim-autova-${tag}-stage.png`, 300);

  const report = {
    tag, url, startedAt: new Date(t0).toISOString(),
    seconds: +((Date.now() - t0) / 1000).toFixed(1),
    finished: final.finished, reason: final.reason,
    rows: final.rows, txtCreate: final.txtCreate, counts: final.counts,
    autoStops: final.autoStops, autoStopStack: final.autoStopStack,
    transport, stall: final.stall, errors: final.errors, voice: final.voice,
    samples, buttons: uiRaw ? JSON.parse(uiRaw) : null
  };
  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(path.join(ROOT, 'logs', `autova-${tag}.json`), JSON.stringify(report, null, 1), 'utf8');
    log('[autova] 报告 →', path.join(ROOT, 'logs', `autova-${tag}.json`));  } catch (e) { log('[autova] 写报告失败', e.message); }

  const rows = final.rows || [];
  const hit = rows.filter((r) => r.hit).length;
  const early = rows.filter((r) => r.jumpMs != null && r.jumpMs < -120).length;
  /* 倍速折算后的「提前跳」：jumpMs 是按 1x 算的，2x 下必须用 jumpMsRate 判 */
  const earlyRate = rows.filter((r) => r.jumpMsRate != null && r.jumpMsRate < -120).length;
  /* 「配音播完了没」：看推进瞬间音频播到的源秒数（ended 标志有时来不及置位） */
  const waitOk = rows.filter((r) => r.dur != null && r.audioAtAdvMs != null &&
    r.audioAtAdvMs >= r.dur * 1000 - 150).length;
  const maxJumpRate = rows.reduce((m, r) => (r.jumpMsRate == null ? m : Math.max(m, Math.abs(r.jumpMsRate))), 0);
  for (let k = lastRows; k < rows.length; k++) logAutovaRow(rows[k]);
  log(`[autova] 汇总: ${hit}/${rows.length} 命中, ${early} 句提前跳(1x 口径), ` +
    `${earlyRate} 句提前跳(倍速口径), ${waitOk}/${rows.length} 句推进时配音已播完, ` +
    `倍速口径最大偏差 ${Math.round(maxJumpRate)}ms, ` +
    `voice=${JSON.stringify(final.voice && {
      sentences: final.voice.sentences, hits: final.voice.hits, misses: final.voice.misses,
      errors: final.voice.errors, blocked: final.voice.blockedAutoplay
    })}`);
  await sleep(300);
  app.quit();
}

/* ------------------------------------------------------------------ 立绘/资源落地验收
 * 不靠肉眼：每张立绘 canvas 都判一次「有没有画出东西」——
 *   local-pixels : 本地图，getImageData 能读写且 alpha>0 的像素 > 0
 *   remote-drawn : 线上图，画进 canvas 后画布被跨域污染（getImageData 抛 SecurityError）
 *                  这本身就证明「图加载成功并且画上去了」
 *   BLANK        : 画布干净且透明 → 立绘没加载（bug 现场）
 * 同时用 webRequest 记录 characters/* 的请求 URL 和状态码（本地 tstory:// / 线上 https）。
 */
async function runStageProbe() {
  await sleep(1200);
  try { win.setSize(1600, 1000); } catch (e) { /* noop */ }
  fs.mkdirSync(PROBE_SHOTDIR, { recursive: true });
  const charReqs = [];
  try {
    win.webContents.session.webRequest.onCompleted((d) => {
      const u = d.url || '';
      if (!/characters\/|char-local\.json/.test(u)) return;
      charReqs.push({ url: u, status: d.statusCode });
    });
  } catch (e) { log('[stageprobe] webRequest hook 失败', e.message); }

  const shot = async (name) => {
    const p = path.join(PROBE_SHOTDIR, name);
    fs.writeFileSync(p, (await win.webContents.capturePage()).toPNG());
    log('[stageprobe] 截图', p);
    return p;
  };
  const report = {
    tag: PROBE_TAG, scene: SIM_SCENE, page: PROBE_PAGE,
    at: new Date().toISOString(), shots: [], charReqs,
  };

  /* --page=classic：验证 #/play/<id> 的后备舞台（我们自己的 StagePlayer）没被列表页路由改坏 */
  if (PROBE_PAGE === 'classic') {
    await evalJs(`location.hash = '#/play/' + encodeURIComponent(${JSON.stringify(SIM_SCENE)})`);
    await sleep(2600);
    const ok = await evalJs(`!!document.querySelector('.stage-page')`);
    const cls = await evalJs(`document.body.className`);
    log('[stageprobe] 经典舞台挂载 =', ok, '| body.class =', cls);
    try { report.classic = { mounted: ok, bodyClass: cls }; } catch { /* noop */ }
    report.shots.push(await shot(`stageprobe-${PROBE_TAG}-classic.png`));
    await sleep(300);
    app.quit();
    return;
  }

  if (PROBE_PAGE === 'play' || PROBE_PAGE === 'both') {
    // 走真实入口：点顶部导航「演出」（和用户手点完全一样）；没有导航时才退回改 hash
    const navClick = await evalJs(`(function(){var a=document.querySelector('.nav-links a[data-nav="play"]'); if(!a) return false; a.click(); return true;})()`);
    if (!navClick) await evalJs(`location.hash = '#/play'`);
    log('[stageprobe] 点导航「演出」=', navClick);
    const ok = await waitForJs(
      `!!document.querySelector('[data-play-id], .play-item, .play-chap, .play-list, .play-sect')`,
      20000, 'play-list');
    log('[stageprobe] 演出列表已渲染 =', ok);
    await sleep(1200);
    const info = await evalJs(`JSON.stringify({
      hash: location.hash,
      items: document.querySelectorAll('[data-play-id], .play-item, .play-chap').length,
      groups: document.querySelectorAll('.play-group, .play-sect').length,
      title: (document.querySelector('.play-head h1, .play-title, .cat-title') || {}).textContent || '',
      text: ((document.getElementById('view') || {}).textContent || '').slice(0, 300)
    })`);
    log('[stageprobe] 演出页 =', info);
    try { report.playPage = JSON.parse(info || '{}'); } catch { /* noop */ }
    report.shots.push(await shot(`stageprobe-${PROBE_TAG}-play.png`));
    // 再滚到第一组章节行，截一张「列表本体」（hero 一屏就占满了）
    await evalJs(`(function(){var c=document.querySelector('#view .cat'); if(c) c.scrollIntoView({block:'start'}); return !!c;})()`);
    await sleep(900);
    await evalJs(`window.scrollBy(0, -60)`);
    await sleep(400);
    report.shots.push(await shot(`stageprobe-${PROBE_TAG}-play-list.png`));
    // 搜索框：过滤前后各数一次可见行，验证检索真的在生效
    const searchInfo = await evalJs(`(function () {
      var inp = document.getElementById('plq');
      if (!inp) return null;
      function vis() {
        return Array.prototype.filter.call(document.querySelectorAll('.pl-row'), function (r) {
          return r.style.display !== 'none';
        }).length;
      }
      var total = vis();
      inp.value = 'act13'; inp.dispatchEvent(new Event('input', { bubbles: true }));
      var hit = vis();
      var cnt = (document.getElementById('plcount') || {}).textContent;
      var first = [].slice.call(document.querySelectorAll('#view .cat')).filter(function (x) {
        return x.style.display !== 'none';
      })[0];
      if (first) first.scrollIntoView({ block: 'start' });
      return JSON.stringify({ total: total, hit: hit, countLabel: cnt });
    })()`);
    log('[stageprobe] 搜索 act13 =', searchInfo);
    try { report.playSearch = JSON.parse(searchInfo || '{}'); } catch { /* noop */ }
    await sleep(900);
    report.shots.push(await shot(`stageprobe-${PROBE_TAG}-play-search.png`));
    await evalJs(`(function(){var i=document.getElementById('plq'); if(i){i.value='';i.dispatchEvent(new Event('input',{bubbles:true}));}})()`);
    await sleep(300);
    // 点第一行，验证「点击直接进演出」真的走 openStage → 主进程 nav → tstory:// 宿主页
    if (PROBE_PAGE === 'play') {
      const clicked = await evalJs(`(function(){var row=document.querySelector('.pl-row'); if(!row) return null; var id=row.dataset.playId; row.click(); return id;})()`);
      log('[stageprobe] 点击章节行 =', clicked);
      const tClick = Date.now();
      while (Date.now() - tClick < 20000 && !String(win.webContents.getURL()).includes('/sim/host.html')) await sleep(200);
      log('[stageprobe] 跳转后 url =', win.webContents.getURL());
    }
  }

  if (PROBE_PAGE === 'play') { await sleep(300); app.quit(); return; }

  const q = new URLSearchParams();
  q.set('scene', SIM_SCENE);
  q.set('back', '');
  q.set('hud', argOf('hud', '0'));
  const url = `tstory://web/sim/host.html?${q.toString()}`;
  log('[stageprobe] url', url);
  try { await win.loadURL(url); } catch (e) { log('[stageprobe] loadURL 报错（继续）', e.message); }
  const t0 = Date.now();
  while (Date.now() - t0 < 30000 && !String(win.webContents.getURL()).includes('/sim/host.html')) await sleep(200);
  const ready = await waitForJs('!!window.__SIM_READY__', 90000, '__SIM_READY__');
  if (ready) {
    report.ready = await evalJs('window.__SIM_READY__.then(r=>JSON.stringify(r)).catch(e=>"ERR:"+e)');
    log('[stageprobe] ready =', report.ready);
  }
  const pre = await waitForJs('!!(window.system && window.system.stats && window.system.stats.click)',
    180000, 'preload');
  const preTxt = await evalJs(`((document.getElementById('dialog_output')||{}).textContent||'')`);
  log('[stageprobe] 预载完成 =', pre, '| 文案:', preTxt);

  // 点「单击开始剧情回顾」，一路推进到第一张立绘进场（最多 maxclicks 次）
  const click = () => evalJs(`(function(){var c=document.getElementById('sys_clicker'); if(!c) return false; c.click(); return true;})()`);
  log('[stageprobe] 第一次点击 =', await click());
  await sleep(1500);
  /* --cue=N：直接让控制条重放到第 N 行（老章节前 80 行都是黑屏独白，靠点击要走很久） */
  const cue = Number(argOf('cue', '-1'));
  if (cue >= 0) {
    const ok = await evalJs(`(function(){var u=window.__SIM_UI__; return !!(u && u.seek && u.seek(${cue}));})()`);
    log('[stageprobe] seek cue =', cue, '->', ok);
    await waitForJs(
      `(function(){var u=window.__SIM_UI__; var s=u&&u.state(); if(!s) return false;` +
      ` if (s.index >= ${cue}) return true; return !s.replay;})()`,
      60000, 'seek-landed');
    log('[stageprobe] seek 后 index =',
      await evalJs(`(window.__SIM_UI__ && window.__SIM_UI__.state().index) || -1`));
    await sleep(1500);
  } else {
    const maxClicks = Number(argOf('maxclicks', '80')) || 80;
    let shownAt = -1;
    for (let i = 0; i < maxClicks; i++) {
      const n = await evalJs(`document.querySelectorAll('#char_left canvas, #char_middle canvas, #char_right canvas').length`);
      if (n > 0) { shownAt = i; log(`[stageprobe] 立绘出现：第 ${i} 次推进后，${n} 张 canvas`); break; }
      await click();
      await sleep(620);
    }
    if (shownAt < 0) log(`[stageprobe] ⚠ 推进 ${maxClicks} 次仍没有立绘 canvas`);
  }
  await sleep(1400);   // 等 drawChar 的 img.onload + fadeIn

  const info = await evalJs(`JSON.stringify((function () {
    var out = {
      charStats: window.__SIM_CHAR_STATS__ || null,
      errs: (window.__SIM_ERRS__ || []).slice(0, 30),
      dlg: ((document.getElementById('dialog_output') || {}).textContent || '').slice(0, 90),
      idx: (window.system && system.txt) ? system.txt.index : null,
      max: (window.system && system.txt) ? system.txt.max : null,
      chars: {}, back: []
    };
    ['char_left', 'char_middle', 'char_right'].forEach(function (id) {
      var box = document.getElementById(id);
      var arr = [];
      if (box) Array.prototype.forEach.call(box.querySelectorAll('canvas'), function (c) {
        var rec = { n: c.getAttribute('data-n') || '', w: c.width, h: c.height, px: 0, tainted: false };
        try {
          var g = c.getContext('2d');
          var d = g.getImageData(0, 0, c.width, c.height).data;
          var n = 0;
          for (var i = 3; i < d.length; i += 16) if (d[i] > 8) { n++; if (n > 5000) break; }
          rec.px = n;
        } catch (e) { rec.tainted = true; }
        rec.verdict = rec.tainted ? 'remote-drawn' : (rec.px > 0 ? 'local-pixels' : 'BLANK');
        arr.push(rec);
      });
      out.chars[id] = arr;
    });
    var b = document.getElementById('sys_back');
    if (b) Array.prototype.forEach.call(b.children, function (e) {
      var m = (e.getAttribute('style') || '').match(/url\\(([^)]+)\\)/);
      out.back.push(m ? decodeURIComponent(m[1].replace(/^["']|["']$/g, '')).split('/').pop() : '');
    });
    return out;
  })())`);
  log('[stageprobe] stage =', info);
  try { report.stage = JSON.parse(info || '{}'); } catch { /* noop */ }
  report.shots.push(await shot(`stageprobe-${PROBE_TAG}-stage.png`));

  const chars = (report.stage && report.stage.chars) || {};
  for (const slot of Object.keys(chars)) {
    for (const c of chars[slot]) log(`[stageprobe] ${slot} ${c.n} ${c.w}x${c.h} -> ${c.verdict}${c.px ? ' px=' + c.px : ''}`);
  }
  const bad = charReqs.filter((r) => r.status && r.status >= 400);
  log(`[stageprobe] 立绘请求 ${charReqs.length} 个，失败 ${bad.length} 个` +
    (bad.length ? '：' + JSON.stringify(bad.slice(0, 10)) : ''));
  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(path.join(ROOT, 'logs', `stageprobe-${PROBE_TAG}.json`),
      JSON.stringify(report, null, 1), 'utf8');
  } catch (e) { log('[stageprobe] 写报告失败', e.message); }
  await sleep(300);
  app.quit();
}

async function runSimtest() {
  const tag = OFFLINE ? 'offline' : 'online';
  log(`[simtest] mode=${tag} scene=${SIM_SCENE} drive=${SIM_DRIVE}`);
  await sleep(1500);
  // 1) 目录页（真实入口的起点）
  await snap(`12-sim-${tag}-00-catalog.png`, 600);

  // 2) 调界面上的「观看演出」同一个函数：openStage(sceneId)
  const url = await evalJs(`window.__tsSimHostUrl ? window.__tsSimHostUrl(${JSON.stringify(SIM_SCENE)},
      {drive:${SIM_DRIVE}, dwell:${SIM_DWELL}}) : null`);
  log('[simtest] host url =', url);
  await evalJs(`window.__tsOpenStage(${JSON.stringify(SIM_SCENE)}, {drive:${SIM_DRIVE}, dwell:${SIM_DWELL}})`, true);

  // 3) 等宿主页加载（导航会换掉渲染进程的 JS 上下文，先看 URL）
  const t0 = Date.now();
  while (Date.now() - t0 < 30000 && !String(win.webContents.getURL()).includes('/sim/host.html')) await sleep(250);
  log('[simtest] now at', win.webContents.getURL());

  const ready = await waitForJs('!!window.__SIM_READY__', 30000, '__SIM_READY__');
  if (ready) {
    const info = await evalJs('window.__SIM_READY__.then(r=>JSON.stringify(r)).catch(e=>"ERR:"+e)');
    log('[simtest] ready:', info);
  }
  // 版式诊断：逻辑画布 960×540 经 zoom 之后应该 16:9 居中
  const layout = await evalJs(`JSON.stringify({
    vw: innerWidth, vh: innerHeight,
    scale: getComputedStyle(document.documentElement).getPropertyValue('--ts-scale'),
    stage: (function () { var r = document.getElementById('sim_stage').getBoundingClientRect();
      return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }; })()
  })`);
  log('[simtest] layout:', layout);

  // 4) 等 selftest 起来并推进几句，中途截一张有立绘+对话的
  await waitForJs('!!window.__SIM_SELFTEST__', 60000, 'selftest-start');
  const mid = await waitForJs('(window.__SIM_SELFTEST__.steps||0) >= 4', 120000, 'selftest-steps');
  log('[simtest] mid ok =', mid);
  await sleep(600);
  await snap(`12-sim-${tag}-01-stage.png`, 200);

  // 5) 等跑完
  const ok = await waitForJs('!!(window.__SIM_SELFTEST__ && window.__SIM_SELFTEST__.finished)', 180000, 'selftest-finish');
  const st = await evalJs('JSON.stringify((window.__SIM_SELFTEST__ && window.__SIM_SELFTEST__.summary) || null)');
  log('[simtest] selftest summary:', st);
  log(`[simtest] external requests blocked: ${blockedRequests.length}`);
  await sleep(800);
  await snap(`12-sim-${tag}-02-advanced.png`, 300);
  log(`[simtest] done ok=${ok}`);
  await sleep(300);
  app.quit();
}

// ------------------------------------------------------------------ 自测（配音连播）
async function runAutotest() {
  await sleep(1600);
  log(`自测开始：${SCENE_ID} 自动连播 ${AUTOTEST_SECONDS}s（从 cue ${AUTOTEST_CUE} 起）`);
  const res = await win.webContents.executeJavaScript(
    `window.__tsAutotest(${JSON.stringify({ id: SCENE_ID, seconds: AUTOTEST_SECONDS, cue: AUTOTEST_CUE })})`, true);
  const summary = {
    id: res && res.id,
    total: res && res.total,
    idx: res && res.idx,
    finished: res && res.finished,
    seconds: res && res.seconds,
    voicePlays: res && res.voicePlays,
    voiceMissing: res && res.voiceMissing,
    maxStallSamples: res && res.maxStallSamples,
  };
  log('自测结果', JSON.stringify(summary));
  const samples = (res && res.samples) || [];
  for (const s of samples) log(`  t=${s.t}s idx=${s.idx} voice=${s.voice} ${s.speaker || ''} ${s.text || ''}`);
  log('配音事件尾部', JSON.stringify((res && res.tail) || []));
  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(path.join(ROOT, 'logs', 'autotest-voice.json'), JSON.stringify(res, null, 1), 'utf8');
  } catch { /* noop */ }
  await sleep(300);
  app.quit();
}

// ------------------------------------------------------------------ 播放控制条验收
/* 注入 tools/sim-ui-test.js，一个 phase 一次干净的页面（reload），
 * 截图请求由页面发起（T._shotReq），这里拍完再放开页面继续。
 * 像素对比用 capturePage 拿到 nativeImage 直接比（和 --frames 同一套 diffBitmaps）。 */
function simUiTestSrc() {
  return fs.readFileSync(path.join(__dirname, 'tools', 'sim-ui-test.js'), 'utf8');
}

async function simUiLoadHost() {
  const q = new URLSearchParams();
  q.set('scene', SIM_SCENE);
  q.set('back', '');
  q.set('hud', argOf('hud', '0'));
  const url = `tstory://web/sim/host.html?${q.toString()}`;
  try { await win.loadURL(url); } catch (e) { log('[simui] loadURL 报错（继续）', e.message); }
  const t0 = Date.now();
  while (Date.now() - t0 < 30000 && !String(win.webContents.getURL()).includes('/sim/host.html')) await sleep(200);
  await waitForJs('!!window.__SIM_READY__', 90000, 'SIM_READY');
  await waitForJs('!!(window.__SIM_UI__ && window.__SIM_UI__.ready())', 60000, 'SIM_UI');
  /* 预载必须等它跑完：引擎的 fileload 回调会往 #dialog_output 里写「正在载入资源:xxx」，
   * 和重放出来的台词抢这块 DOM —— 不等就会拍到状态文案，画面指纹也被污染。 */
  await waitForJs('!!(window.system && window.system.stats && window.system.stats.click)', 180000, 'preload');
  await waitForJs(`/资源加载完毕|单击开始/.test(((document.getElementById('dialog_output')||{}).textContent)||'')`,
    20000, 'preload-text');
  await evalJs(simUiTestSrc());
  await waitForJs('!!window.__SIMUITEST__', 15000, 'SIMUITEST');
  log('[simui] 宿主页就绪', url);
  return url;
}

/* 拍一张「静帧」：连拍两次比对，画面稳定了才算数（淡入动画/懒加载图都躲开）。
 * stable=false 时直拍一张（快进中画面本来就在动）。 */
async function snapStable(name, clip, shots, stable) {
  let prev = null, use = null, diff = null;
  if (stable === false) {
    use = clip ? await win.webContents.capturePage(clip) : await win.webContents.capturePage();
  }
  for (let i = 0; stable !== false && i < 5; i++) {
    const img = clip ? await win.webContents.capturePage(clip) : await win.webContents.capturePage();
    if (prev) {
      const d = diffBitmaps(prev, img);
      diff = d;
      use = img;
      if (d.changed <= Math.max(8, Math.round(d.px * 0.00002))) break;   /* 0.002% 以内算静帧 */
    }
    prev = img;
    await sleep(240);
  }
  if (!use) use = prev;
  fs.mkdirSync(SHOT_DIR, { recursive: true });
  const file = `15-simui-${SIMUI_TAG}-${name}.png`;
  fs.writeFileSync(path.join(SHOT_DIR, file), use.toPNG());
  log('[simui] 截图', file, `${use.getSize().width}x${use.getSize().height}`,
    'stability', JSON.stringify(diff));
  if (shots) shots[name] = use;
  return use;
}

async function simUiRunPhase(name, shots) {
  const code = `window.__SIMUITEST__.run(${JSON.stringify(name)})`;
  const pending = win.webContents.executeJavaScript(code, true).catch((e) => ({
    phase: name, error: String((e && e.stack) || e), logs: []
  }));
  let logged = 0;
  const start = Date.now();
  while (true) {
    await sleep(120);
    const reqRaw = await evalJs(
      `window.__SIMUITEST__ && window.__SIMUITEST__._shotReq ? JSON.stringify(window.__SIMUITEST__._shotReq) : null`);
    if (reqRaw) {
      let req = null;
      try { req = JSON.parse(reqRaw); } catch (e) { /* noop */ }
      if (req) await snapStable(req.name, req.clip, shots, req.stable);
      await evalJs('window.__SIMUITEST__._shotReq = null');
      continue;
    }
    const logsRaw = await evalJs(`JSON.stringify((window.__SIMUITEST__ && window.__SIMUITEST__.logs) || [])`);
    try {
      const logs = logsRaw ? JSON.parse(logsRaw) : [];
      for (let k = logged; k < logs.length; k++) log(`[simui:${name}]`, logs[k]);
      logged = Math.max(logged, logs.length);
    } catch (e) { /* noop */ }
    const running = await evalJs('!!(window.__SIMUITEST__ && window.__SIMUITEST__.running)');
    if (!running) {
      await sleep(200);
      const again = await evalJs(
        'window.__SIMUITEST__ && window.__SIMUITEST__._shotReq ? JSON.stringify(window.__SIMUITEST__._shotReq) : null');
      if (!again) break;
      continue;
    }
    if (Date.now() - start > 6 * 60 * 1000) { log('[simui] phase 超时', name); break; }
  }
  return await pending;
}

function sigDiff(a, b) {
  if (!a || !b) return { ok: false, reason: 'missing' };
  const out = { ok: true, diff: [] };
  const keys = ['back', 'char', 'image', 'masker', 'item', 'idx', 'max', 'name', 'text', 'dialogShown'];
  for (const k of keys) {
    const ja = JSON.stringify(a[k]), jb = JSON.stringify(b[k]);
    if (ja !== jb) { out.ok = false; out.diff.push({ key: k, a: a[k], b: b[k] }); }
  }
  return out;
}

/* 画面指纹 vs 剧本推算出来的「应该长什么样」：
 * 立绘按 slot 比 data-n 基名，背景比文件名。 */
function sigVsExpect(sig, exp) {
  if (!sig || !exp) return { ok: false, reason: 'missing' };
  const got = {}, want = {};
  for (const k of ['char_left', 'char_middle', 'char_right']) {
    const v = sig.char ? sig.char[k] : null;
    got[k] = (v && v.length) ? v.map((x) => String(x).split('@')[0]) : [];
    want[k] = exp.slots[k] ? [exp.slots[k]] : [];
  }
  const bgGot = (sig.back || []).map((f) => String(f).replace(/\.png$/i, ''));
  const bgWant = exp.bg ? [exp.bg] : [];
  const charsOk = JSON.stringify(got) === JSON.stringify(want);
  const bgOk = JSON.stringify(bgGot) === JSON.stringify(bgWant);
  return { ok: charsOk && bgOk, charsOk, bgOk, got, want, bgGot, bgWant };
}

async function runSimUi() {
  await sleep(1200);
  try { win.setSize(1600, 1000); } catch (e) { /* noop */ }
  await sleep(400);
  /* 把页面里 [sim-ui] 的日志捞到主进程日志里（跳转/倍速/自动恢复都靠它排查） */
  try {
    win.webContents.on('console-message', (e, level, message) => {
      if (typeof message === 'string' && message.indexOf('[sim-ui]') === 0) log('[renderer]', message);
    });
  } catch (e) { /* noop */ }
  const report = {
    tag: SIMUI_TAG, scene: SIM_SCENE, at: new Date().toISOString(),
    phases: {}, sig: {}, pixel: {}, checks: {}, shots: []
  };
  const shots = {};
  for (const name of SIMUI_PHASES) {
    log(`[simui] ===== ${name} =====`);
    await simUiLoadHost();
    const res = await simUiRunPhase(name, shots);
    report.phases[name] = res;
    if (!res || res.error) log(`[simui] ${name} 失败:`, res && res.error);
    await sleep(300);
  }

  const R = report.phases;
  const get = (p) => (R[p] && R[p].result) || null;
  /* ---- 回退重建：指纹 + 像素 ---- */
  const ref = get('ref'), seek = get('seek');
  if (ref && seek) {
    report.sig['seek20'] = sigDiff(ref.sig20, seek.sigBack20);
    report.sig['seek150'] = sigDiff(ref.sig150, seek.sigFwd150);
    report.sig['scene100vs20'] = sigDiff(ref.sig20, seek.sig100);
    /* 独立参照：重放结果 vs 直接扫剧本命令算出来的期望画面 */
    report.expect = {
      ref20: sigVsExpect(ref.sig20, ref.exp20),
      ref150: sigVsExpect(ref.sig150, ref.exp150),
      back20: sigVsExpect(seek.sigBack20, seek.expBack20),
      fwd150: sigVsExpect(seek.sigFwd150, seek.expFwd150),
      a100: sigVsExpect(seek.sig100, seek.exp100)
    };
  }
  const cmp = (na, nb) => {
    const A = shots[na], B = shots[nb];
    if (!A || !B) return null;
    const d = diffBitmaps(A, B);
    return { changed: d.changed, px: d.px, pct: +((d.changed / d.px) * 100).toFixed(3), maxDelta: d.maxDelta, meanAbs: d.meanAbs };
  };
  report.pixel['back20_vs_ref20'] = cmp('back20', 'ref20');
  report.pixel['fwd150_vs_ref150'] = cmp('fwd150', 'ref150');
  report.pixel['a100_vs_ref20'] = cmp('a100', 'ref20');

  /* ---- 结论 ---- */
  const rate = get('rate'), typing = get('typing'), ff = get('ff'), keys = get('keys'), bar = get('bar');
  const autoseek = get('autoseek');
  const checks = report.checks;
  checks.seekBackSigSame = !!(report.sig.seek20 && report.sig.seek20.ok);
  checks.seekBackPixelSame = !!(report.pixel.back20_vs_ref20 &&
    report.pixel.back20_vs_ref20.pct < 0.05);
  /* 画面重建是否「真的好」：不只看两次重放彼此一致，还要对上剧本推算的立绘/背景 */
  checks.backSceneOk = !!(report.expect && report.expect.back20 && report.expect.back20.ok);
  checks.fwdSceneOk = !!(report.expect && report.expect.fwd150 && report.expect.fwd150.ok);
  checks.sceneChanged = !!(report.pixel.a100_vs_ref20 && report.pixel.a100_vs_ref20.pct > 5);
  checks.seekFwdSigSame = !!(report.sig.seek150 && report.sig.seek150.ok);
  checks.seekFwdPixelSame = !!(report.pixel.fwd150_vs_ref150 &&
    report.pixel.fwd150_vs_ref150.pct < 0.05);
  checks.rate = rate && rate.ratio;
  checks.rateOk = !!(rate && rate.ratio >= 1.8 && rate.ratio <= 2.2);
  checks.typing = typing && { x1: typing.x1 && typing.x1.ms, x2: typing.x2 && typing.x2.ms, ratio: typing.ratio, chars: typing.lineLen };
  checks.typingOk = !!(typing && typing.ratio >= 1.8 && typing.ratio <= 2.2);
  checks.ff = ff && {
    started: ff.started, advanceDuring: ff.advanceDuring,
    stoppedAt: ff.stoppedAt, idxAfterStop: ff.idxAfterStop, advanceAfterStop: ff.advanceAfterStop,
    sameSentence: ff.sameSentence
  };
  /* 松手后 index 最多 +1（当前这句的打字机收尾，引擎 txt_stop 里 index++），
   * 而且必须还是同一句 —— 那不算「又跳了一句」 */
  checks.ffOk = !!(ff && ff.started && ff.advanceDuring >= 2 &&
    (ff.advanceAfterStop === 0 || (ff.advanceAfterStop === 1 && ff.sameSentence)));
  checks.keys = keys && {
    right: keys.afterRight && keys.afterRight.ok,
    left: keys.afterLeft && keys.afterLeft.ok,
    paused: keys.pausedAfterSpace, resumed: keys.pausedAfterSpace2,
    typedAtPause: keys.typedAtPause, typedWhilePaused: keys.typedWhilePaused,
    typedAfterResume: keys.typedAfterResume,
    rateUp: keys.rateAfterBracket, rateDown: keys.rateAfterBracket2
  };
  checks.keysOk = !!(keys && keys.afterRight && keys.afterRight.ok &&
    keys.afterLeft && keys.afterLeft.ok &&
    keys.pausedAfterSpace === true && keys.pausedAfterSpace2 === false &&
    keys.typedWhilePaused === keys.typedAtPause &&
    keys.typedAfterResume > keys.typedAtPause &&
    keys.rateAfterBracket > 1 && keys.rateAfterBracket2 === 1);
  checks.autoseek = autoseek && {
    autoOn: autoseek.autoOn, autoAfterSeek: autoseek.autoAfterSeek,
    autoLater: autoseek.autoLater, movedAfterSeek: autoseek.movedAfterSeek,
    idxBeforeSeek: autoseek.idxBeforeSeek, idxAfterSeek: autoseek.idxAfterSeek,
    idxLater: autoseek.idxLater, voice: autoseek.voiceSummary
  };
  checks.autoseekOk = !!(autoseek && autoseek.autoOn && autoseek.autoAfterSeek &&
    autoseek.autoLater && autoseek.movedAfterSeek >= 1);
  checks.bar = bar && bar.bar;
  checks.barNoOverlap = !!(bar && bar.bar && bar.bar.overlap <= 0);

  log('[simui] ===== 汇总 =====');
  log('[simui] 回退 20 画面指纹一致 =', checks.seekBackSigSame,
    '| 像素差', report.pixel.back20_vs_ref20 && report.pixel.back20_vs_ref20.pct + '%',
    '| 对上剧本期望 =', checks.backSceneOk,
    JSON.stringify(report.expect && report.expect.back20 && {
      got: report.expect.back20.got, want: report.expect.back20.want,
      bgGot: report.expect.back20.bgGot, bgWant: report.expect.back20.bgWant
    }));
  log('[simui] 前进 150 画面指纹一致 =', checks.seekFwdSigSame,
    '| 像素差', report.pixel.fwd150_vs_ref150 && report.pixel.fwd150_vs_ref150.pct + '%',
    '| 对上剧本期望 =', checks.fwdSceneOk,
    JSON.stringify(report.expect && report.expect.fwd150 && {
      got: report.expect.fwd150.got, want: report.expect.fwd150.want,
      bgGot: report.expect.fwd150.bgGot, bgWant: report.expect.fwd150.bgWant
    }));
  log('[simui] 第100句 vs 第20句 画面差异 =', report.pixel.a100_vs_ref20 && report.pixel.a100_vs_ref20.pct + '%');
  log('[simui] 倍速：', JSON.stringify(rate && { ratio: rate.ratio, samples: (rate.samples || []).map((s) => ({ rate: s.rate, wallMs: s.wallMs, durSrc: s.durSrc, playbackRate: s.playbackRate })) }));
  log('[simui] 打字机：', JSON.stringify(checks.typing));
  log('[simui] 快进：', JSON.stringify(checks.ff));
  log('[simui] 快捷键：', JSON.stringify(checks.keys));
  log('[simui] 自动+跳转：', JSON.stringify(checks.autoseek));
  log('[simui] 控制条：', JSON.stringify(checks.bar));
  log('[simui] 结论：', JSON.stringify({
    seekBack: checks.seekBackSigSame && checks.seekBackPixelSame,
    backSceneOk: checks.backSceneOk,
    sceneChanged: checks.sceneChanged,
    seekFwd: checks.seekFwdSigSame && checks.seekFwdPixelSame,
    fwdSceneOk: checks.fwdSceneOk,
    rate: checks.rateOk, typing: checks.typingOk, ff: checks.ffOk, keys: checks.keysOk,
    autoseek: checks.autoseekOk, barNoOverlap: checks.barNoOverlap
  }));
  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(path.join(ROOT, 'logs', `simui-${SIMUI_TAG}.json`), JSON.stringify(report, null, 1), 'utf8');
    log('[simui] 报告 →', path.join(ROOT, 'logs', `simui-${SIMUI_TAG}.json`));
  } catch (e) { log('[simui] 写报告失败', e.message); }
  await sleep(300);
  app.quit();
}

// ------------------------------------------------------------------ 后端/索引验收
/* --ui=<search|gen|fail>：把「应用自己拉起后端 + 自己建索引 + 失败了能重试」
 * 这套体验拍成截图。截图 → docs/screenshots/backend/，结论 → logs/ui-<tag>.json */
const UI_SHOT_DIR = path.join(SHOT_DIR, 'backend');

const pageEval = (expr) => win.webContents.executeJavaScript(expr, true);

async function waitPage(expr, timeoutMs, every) {
  const t0 = Date.now();
  while (Date.now() - t0 < (timeoutMs || 5000)) {
    try {
      const v = await pageEval(expr);
      if (v) return v;
    } catch { /* 页面还没加载完 */ }
    await sleep(every || 400);
  }
  return null;
}

async function runUiProbe() {
  const tag = UI_PROBE || 'all';
  /* --tag=warm 之类给截图加后缀，冷启动/热启动的证据不会互相覆盖 */
  const suffix = argOf('tag', '');
  const shot = (n) => (suffix ? n.replace(/\.png$/, `.${suffix}.png`) : n);
  const out = { tag, at: new Date().toISOString(), backendAtStart: backendSnapshot() };
  const record = (k, v) => { out[k] = v; log(`[ui] ${k} =`, JSON.stringify(v)); };
  log(`[ui] 验收模式 ${tag}`);

  if (tag === 'search' || tag === 'all') {
    const t0 = Date.now();
    await win.loadFile(path.join(WEB, 'search.html'));
    await waitPage('!!(window.__tsSearch && window.__tsSearch.state)', 30000);
    const st0 = await waitPage(
      '(function(){var s=window.__tsSearch.state.status;if(!s)return null;'
      + 'if(s.building)return {building:true,percent:s.percent,progress:s.progress};'
      + 'if(s.ready)return {building:false,ready:true,builtAt:s.builtAt};'
      + 'return null})()',
      40000, 300
    );
    if (st0 && st0.building) {
      await sleep(1500);
      const build1 = await pageEval(
        '(function(){var s=window.__tsSearch.state.status;'
        + 'return s&&s.building?{percent:s.percent,progress:s.progress}:null})()'
      );
      await snapInto(UI_SHOT_DIR, shot('20-search-index-building.png'), 300);
      record('building', build1 || st0);
    } else {
      record('building', null);
      record('warmStart', { skippedBuild: true, ms: Date.now() - t0, builtAt: st0 && st0.builtAt });
    }
    const ready = await waitPage(
      '(function(){var s=window.__tsSearch.state.status;'
      + 'return s&&s.ready?{docs:s.docs,chapters:s.chapters,builtAt:s.builtAt}:null})()',
      420000, 900
    );
    record('ready', ready);
    record('readyMs', Date.now() - t0);
    await snapInto(UI_SHOT_DIR, shot('21-search-index-ready.png'), 800);
    await pageEval('window.__tsSearch.search("\u5854\u59ae")');
    await sleep(3000);
    record('results', await pageEval(
      '(function(){return {n:document.querySelectorAll(".result").length,'
      + 'qstat:(document.querySelector("#qstat")||{}).textContent,'
      + 'note:(document.querySelector("#filterNote")||{}).textContent}})()'
    ));
    await snapInto(UI_SHOT_DIR, shot('22-search-results.png'), 500);
  }

  if (tag === 'gen' || tag === 'all') {
    await win.loadFile(path.join(WEB, 'gen.html'));
    record('chapters', await waitPage(
      '(function(){return window.__tsGen && window.__tsGen.state.flat.length ? window.__tsGen.state.flat.length : 0})()',
      120000
    ));
    const scene = argOf('scene', '') || await pageEval(
      '(function(){var S=window.__tsGen.state;'
      + 'var dry=S.flat.filter(function(c){return !c.hasAudio;});'
      + 'return (dry[0]||S.flat[0]||{}).id||null})()'
    );
    record('scene', scene);
    await pageEval(`window.__tsGen.select(${JSON.stringify(scene)})`);
    await waitPage('!!(window.__tsGen.state.cast)', 120000);
    record('voice', await pageEval(
      '(function(){var S=window.__tsGen.state,C=S.cast;'
      + 'var row=(C.speakers||[]).filter(function(r){return !r.narration;})[0]||(C.speakers||[])[0];'
      + 'if(!row)return null;var cur=S.mapping[row.speaker]||row.voice;'
      + 'var opts=(C.voiceOptions||[]).filter(function(v){return v.id!==cur;});'
      + 'var picked=opts.filter(function(v){return v.npc;})[0]||opts[0];if(!picked)return null;'
      + 'window.__tsGen.setVoice(row.speaker,picked.id);'
      + 'return {speaker:row.speaker,from:cur,to:picked.id,count:row.count}})()'
    ));
    await pageEval(
      '(function(){document.querySelector("#genLimit").value="5";'
      + 'var f=document.querySelector("input[name=genmode][value=fill]");'
      + 'if(f)f.checked=true;return true})()'
    );
    await sleep(400);
    await pageEval('document.querySelector("#genBtn").click()');
    await sleep(5000);
    await snapInto(UI_SHOT_DIR, shot('23-gen-running.png'), 400);
    record('job', await waitPage(
      '(function(){var S=window.__tsGen.state,j=S.lastJob;'
      + 'if(S.busy||!j)return null;'
      + 'return {status:j.status,done:j.done,total:j.total,phase:j.phase,error:j.error,'
      + 'prog:(document.querySelector("#progText")||{}).textContent,'
      + 'cast:(document.querySelector("#castDirty")||{}).textContent}})()',
      900000, 700
    ));
    await snapInto(UI_SHOT_DIR, shot('24-gen-done.png'), 700);
  }

  if (tag === 'fail' || tag === 'all') {
    await win.loadFile(path.join(WEB, 'search.html'));
    const fail = await waitPage(
      '(function(){var b=document.querySelector(".backend-fail");if(!b)return null;'
      + 'return {text:b.textContent.replace(/\\s+/g," ").slice(0,400),'
      + 'retry:!!document.querySelector("#retryBackend")}})()',
      120000, 500
    );
    record('backendFail', fail);
    await snapInto(UI_SHOT_DIR, shot('25-backend-fail.png'), 600);
    if (fail && fail.retry) {
      await pageEval('document.querySelector("#retryBackend").click()');
      await sleep(500);
      await snapInto(UI_SHOT_DIR, shot('26-backend-retry.png'), 200);
      await sleep(2500);
      record('afterRetry', await pageEval(
        '(function(){var r=document.querySelector("#results");'
        + 'return r?r.textContent.replace(/\\s+/g," ").slice(0,300):""})()'
      ));
      await snapInto(UI_SHOT_DIR, shot('26b-backend-retry-after.png'), 400);
    }
  }

  try {
    fs.mkdirSync(path.join(ROOT, 'logs'), { recursive: true });
    fs.writeFileSync(path.join(ROOT, 'logs', `ui-${tag}.json`), JSON.stringify(out, null, 1), 'utf8');
    log('[ui] 报告 →', path.join('logs', `ui-${tag}.json`));
  } catch { /* 忽略 */ }
  log('[ui] 结束', JSON.stringify(out));
  await sleep(300);
  app.quit();
}

/* --setup-shot=<progress|done|fail|model|ready>：首启准备页实拍验收（开发/QA 用）。
 *   progress：藏起 data/ 后点「全部开始」，13 秒后截图 → 再点取消截图
 *   done    ：data/ 齐全时强制加载 setup 页，截「全部就绪 + 进入」
 *   fail    ：模型目录指向坏路径，点下载 → 截「失败」态
 *   model   ：模型下载进行中 → 取消 → 再点重试（验证断点续传的入口）
 *   ready   ：走正常首启判断，data/ 齐全时应直接落到 index.html
 *   enter   ：准备页点「进入」→ 同一窗口跳 index.html
 * 截图写 docs/screenshots/setup/，不改变正常启动行为。 */
const SETUP_SHOT = argOf('setup-shot', '');
const SETUP_SHOT_DIR = path.join(SHOT_DIR, 'setup');

async function runSetupShot(snap) {
  const shot = async (name, waitMs) => {
    await sleep(waitMs || 900);
    fs.mkdirSync(SETUP_SHOT_DIR, { recursive: true });
    const img = await win.webContents.capturePage();
    fs.writeFileSync(path.join(SETUP_SHOT_DIR, name), img.toPNG());
    log('[setup-shot]', name, win.webContents.getURL());
  };
  log('[setup-shot] mode =', SETUP_SHOT);
  if (SETUP_SHOT === 'ready') {
    await decideEntry(snap);
    await shot('30-main-interface.png', 2600);
    log('[setup-shot] 当前页 =', win.webContents.getURL());
    await sleep(200);
    app.quit();
    return;
  }
  if (SETUP_SHOT === 'enter') {
    // 准备页点「进入」→ 同一窗口跳到 index.html（验收「不需要重开窗口」）
    await loadSetupPage();
    await sleep(3200);
    const clicked = await win.webContents.executeJavaScript(
      '(function(){var b=document.getElementById("btnEnter");if(!b||b.hidden)return false;b.click();return true;})()',
      true,
    ).catch(() => false);
    log('[setup-shot] 进入按钮点击 =', clicked);
    await sleep(3000);
    await shot('31-entered-from-setup.png', 400);
    log('[setup-shot] 当前页 =', win.webContents.getURL());
    app.quit();
    return;
  }
  if (SETUP_SHOT === 'reenter') {
    await decideEntry(snap);
    await sleep(2800);
    await shot('50-main-with-setup-entry.png', 400);
    const clicked = await win.webContents.executeJavaScript(
      '(function(){var a=document.getElementById("navSetup");if(!a)return false;a.click();return true;})()',
      true,
    ).catch(() => false);
    log('[setup-shot] nav 准备入口点击 =', clicked);
    await sleep(3200);
    await shot('51-setup-reentered.png', 300);
    log('[setup-shot] 当前页 =', win.webContents.getURL());
    app.quit();
    return;
  }
  await loadSetupPage();
  await sleep(2800);
  if (SETUP_SHOT === 'done') {
    await shot('90-setup-done.png', 700);
    app.quit();
    return;
  }
  if (SETUP_SHOT === 'progress') {
    await win.webContents.executeJavaScript('document.querySelector("#btnAll").click()', true);
    await sleep(13000);
    await shot('10-setup-progress.png', 200);
    await win.webContents.executeJavaScript('document.querySelector("#btnCancel").click()', true);
    await sleep(4500);
    await shot('11-setup-cancelled.png', 200);
    app.quit();
    return;
  }
  if (SETUP_SHOT === 'fail') {
    await win.webContents.executeJavaScript(
      'document.querySelector(".setup-card[data-key=model] [data-role=act]").click()', true);
    await sleep(9000);
    await shot('20-setup-failed.png', 300);
    app.quit();
    return;
  }
  if (SETUP_SHOT === 'model') {
    const startModel =
      'document.querySelector(".setup-card[data-key=model] [data-role=act]").click()';
    await win.webContents.executeJavaScript(startModel, true);
    await sleep(13000);
    await shot('40-setup-model-progress.png', 200);
    await win.webContents.executeJavaScript('document.querySelector("#btnCancel").click()', true);
    await sleep(4500);
    await shot('41-setup-model-cancelled.png', 200);
    await win.webContents.executeJavaScript(startModel, true);   // 取消后重试
    await sleep(9000);
    await shot('42-setup-model-retry.png', 200);
    await win.webContents.executeJavaScript('document.querySelector("#btnCancel").click()', true);
    await sleep(3500);
    app.quit();
    return;
  }
  log('[setup-shot] 不认识的模式', SETUP_SHOT);
  app.quit();
}

// ------------------------------------------------------------------ 生命周期
app.whenReady().then(async () => {
  if (app.dock) app.dock.setIcon(APP_ICON);
  if (OFFLINE) installOfflineGate();
  registerProtocol();
  registerBackendIpc();
  registerIpc();
  createWindow();
  // 便携包自检失败：launcher 不会起后端，这里直接给本地错误页（不弹系统对话框）
  if (!TEST_MODE && (PACK_DEPS_MISSING || PACK_COMPLETE === '0' || PACK_BACKEND_ERROR)) {
    const why = PACK_DEPS_MISSING
      ? '缺少运行依赖：' + PACK_DEPS_MISSING
      : (PACK_BACKEND_ERROR
        ? '本地后端没有启动起来：' + PACK_BACKEND_ERROR
        : '安装包不完整：分片没有全部解压到同一个目录');
    log('[setup] 包体检/后端失败 →', why);
    await showBroken({ error: why, python: process.env.TS_PYTHON || '' });
    return;
  }
  const snap = await startBackend();   // 不等窗口：窗口已经用 index.html 的启动遮罩占位
  log(`数据目录 ${DATA}`);
  if (TEST_MODE) return;               // 自动化验收始终进 index.html
  try {
    if (SETUP_SHOT) await runSetupShot(snap);
    else await decideEntry(snap);
  } catch (e) {
    log('[setup] 入口判断异常', e.stack || e.message);
  }
});

app.on('window-all-closed', () => { app.quit(); });
app.on('activate', () => { if (!win) createWindow(); });
/* 退出必须把 uvicorn（及其派生进程）一起带走，Windows 下要整棵进程树 */
app.on('before-quit', () => { flushProgress(); stopBackendSync(); });
app.on('will-quit', () => { stopBackendSync(); });
process.on('exit', () => { stopBackendSync(); });
process.on('uncaughtException', (e) => log('未捕获异常', e.stack || e));
