/**
 * 极简 CDP 客户端（Node 24 自带 WebSocket，无 npm 依赖）。
 *
 * 只实现测试需要的东西：起 headless Chrome、开 target、导航、evaluate、
 * 真实鼠标点击 / 悬停、输入、截屏、console / 异常 / 网络事件收集、JS dialog。
 *
 * 临时 user-data-dir 默认**用完即删**（run_all --keep 时才保留）。
 */
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const CHROME_CANDIDATES = [
  process.env.TS_CHROME || '',
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
];

export function findChrome() {
  for (const p of CHROME_CANDIDATES) {
    if (p && existsSync(p)) return p;
  }
  return null;
}

function killTree(proc) {
  if (!proc || proc.killed || proc.exitCode !== null) return;
  try {
    if (process.platform === 'win32') {
      // Chrome 会 spawn 一堆子进程，proc.kill() 只杀父进程，会留孤儿
      spawnSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      proc.kill('SIGKILL');
    }
  } catch { /* noop */ }
}

function rmProfile(dir) {
  if (!dir) return true;
  if (dirname(resolve(dir)) !== resolve(tmpdir()) || !/^ts-cdp-[a-z0-9]{6}$/i.test(basename(dir))) {
    throw new Error('临时浏览器目录越界，取消清理');
  }
  try {
    rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 150 });
    return !existsSync(dir);
  } catch (err) {
    if (existsSync(dir)) console.warn('[cdp] 临时目录仍被占用', err.code, err.path);
    return !existsSync(dir);
  }
}

function waitExit(proc, timeoutMs = 8000) {
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return Promise.resolve(true);
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(false), timeoutMs);
    proc.once('exit', () => { clearTimeout(timer); resolve(true); });
  });
}

class CdpConnection {
  constructor(ws) {
    this.ws = ws;
    this.nextId = 0;
    this.pending = new Map();
    this.listeners = new Set();
    ws.addEventListener('message', (ev) => this._onMessage(ev));
    ws.addEventListener('close', () => {
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer);
        reject(new Error('CDP 连接已关闭'));
      }
      this.pending.clear();
    });
  }

  _onMessage(ev) {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.id && this.pending.has(msg.id)) {
      const { resolve, reject, timer } = this.pending.get(msg.id);
      clearTimeout(timer);
      this.pending.delete(msg.id);
      if (msg.error) reject(new Error(`${msg.error.message} (${msg.error.code})`));
      else resolve(msg.result);
      return;
    }
    for (const fn of this.listeners) {
      try { fn(msg); } catch { /* 监听器异常不影响协议 */ }
    }
  }

  on(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  send(method, params = {}, sessionId = undefined, timeoutMs = 60000) {
    const id = ++this.nextId;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP 超时：${method}`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify(payload));
    });
  }

  close() {
    try { this.ws.close(); } catch { /* noop */ }
  }
}

function argToText(a) {
  if (!a) return '';
  if (Object.prototype.hasOwnProperty.call(a, 'value')) {
    return typeof a.value === 'string' ? a.value : JSON.stringify(a.value);
  }
  if (a.unserializableValue) return String(a.unserializableValue);
  if (a.description) return String(a.description);
  return a.type || '';
}

function stackToText(stack) {
  if (!stack || !stack.callFrames) return '';
  return stack.callFrames
    .slice(0, 4)
    .map((f) => `${f.functionName || '(anonymous)'} @${(f.url || '').split('/').pop()}:${(f.lineNumber ?? 0) + 1}`)
    .join(' <- ');
}

let exitHooked = false;
const children = new Set();
const profiles = new Set();

export async function launchBrowser({
  chrome, headless = true, extraArgs = [], timeoutMs = 30000, keepProfile = false,
} = {}) {
  const exe = chrome || findChrome();
  if (!exe) throw new Error('没有找到 Chrome/Chromium/Edge');
  const profile = mkdtempSync(join(tmpdir(), 'ts-cdp-'));
  profiles.add(profile);
  const args = [
    headless ? '--headless=new' : '',
    '--disable-gpu',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-component-update',
    '--disable-sync',
    '--disable-extensions',
    '--mute-audio',
    '--hide-scrollbars',
    '--window-size=1440,900',
    '--remote-debugging-port=0',
    `--user-data-dir=${profile}`,
    ...extraArgs,
    'about:blank',
  ].filter(Boolean);

  const proc = spawn(exe, args, { stdio: ['ignore', 'pipe', 'pipe'] });
  children.add(proc);
  if (!exitHooked) {
    exitHooked = true;
    process.on('exit', () => {
      for (const c of children) killTree(c);
      if (!keepProfile) for (const p of profiles) rmProfile(p);
    });
  }

  let banner = '';
  let wsUrl;
  try {
    wsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error(`Chrome 没在 ${timeoutMs}ms 内报出 DevTools 地址：\n${banner.slice(-2000)}`)),
        timeoutMs,
      );
      const onData = (d) => {
        banner += d.toString();
        const m = /DevTools listening on (ws:\/\/\S+)/.exec(banner);
        if (m) { clearTimeout(timer); resolve(m[1]); }
      };
      proc.stderr.on('data', onData);
      proc.stdout.on('data', onData);
      proc.on('exit', (code) => {
        clearTimeout(timer);
        reject(new Error(`Chrome 提前退出（code=${code}）：\n${banner.slice(-2000)}`));
      });
    });

    const ws = new WebSocket(wsUrl);
    await new Promise((resolve, reject) => {
      ws.addEventListener('open', resolve, { once: true });
      ws.addEventListener('error', (e) => reject(new Error(`WebSocket 连接失败：${e.message || e}`)), { once: true });
    });
    const conn = new CdpConnection(ws);

    const state = { profile, profileCleaned: false, chromeExited: false };
    return {
      conn,
      proc,
      profile,
      wsUrl,
      get profileCleaned() { return state.profileCleaned; },
      get chromeExited() { return state.chromeExited; },
      async newPage() {
        const { targetId } = await conn.send('Target.createTarget', { url: 'about:blank' });
        const { sessionId } = await conn.send('Target.attachToTarget', { targetId, flatten: true });
        const page = new Page(conn, targetId, sessionId);
        await page._init();
        return page;
      },
      async close() {
        // 先让 Chrome 关闭自己的网络、扩展和缓存进程。直接杀父进程可能留下写入中的文件。
        try { await conn.send('Browser.close', {}, undefined, 2500); } catch { /* 退出时连接也会关闭 */ }
        try { conn.close(); } catch { /* noop */ }
        if (!await waitExit(proc, 3500)) killTree(proc);
        state.chromeExited = await waitExit(proc);
        if (state.chromeExited) children.delete(proc);
        if (!keepProfile && state.chromeExited) {
          for (const delay of [0, 300, 1000, 2000]) {
            if (delay) await sleep(delay);
            if (rmProfile(profile)) { state.profileCleaned = true; break; }
          }
        }
        if (keepProfile || state.profileCleaned) profiles.delete(profile);
      },
    };
  } catch (e) {
    children.delete(proc);
    killTree(proc);
    await waitExit(proc);
    if (!keepProfile) rmProfile(profile);
    profiles.delete(profile);
    throw e;
  }
}

export class Page {
  constructor(conn, targetId, sessionId) {
    this.conn = conn;
    this.targetId = targetId;
    this.sessionId = sessionId;
    this.consoleErrors = [];   // Runtime.consoleAPICalled type=error/assert
    this.exceptions = [];      // Runtime.exceptionThrown
    this.logEntries = [];      // Log.entryAdded level=error（含网络 404，仅提示）
    this.badResources = [];    // script / stylesheet / document 4xx/5xx
    this.requests = [];        // Network.requestWillBeSent 摘要
    this.responses = [];       // Network.responseReceived 摘要（status/url/type）
    this.dialogs = [];         // Page.javascriptDialogOpening
    this._reqUrls = new Map(); // requestId -> url（loadingFailed 只给 id）
  }

  async _init() {
    const sid = this.sessionId;
    this.conn.on((msg) => {
      if (msg.sessionId !== sid) return;
      const p = msg.params || {};
      switch (msg.method) {
        case 'Runtime.consoleAPICalled': {
          const type = p.type || '';
          const text = (p.args || []).map(argToText).join(' ');
          if (type === 'error' || type === 'assert') {
            this.consoleErrors.push({ type, text, where: stackToText(p.stackTrace) });
          }
          break;
        }
        case 'Runtime.exceptionThrown': {
          const d = p.exceptionDetails || {};
          const ex = d.exception || {};
          this.exceptions.push({
            text: ex.description || d.text || '(无描述)',
            url: d.url || '',
            line: (d.lineNumber ?? 0) + 1,
            column: (d.columnNumber ?? 0) + 1,
            stack: stackToText(d.stackTrace),
          });
          break;
        }
        case 'Log.entryAdded': {
          const e = p.entry || {};
          if (e.level === 'error') {
            this.logEntries.push({
              source: e.source || '',
              text: e.text || '',
              url: e.url || '',
              line: e.lineNumber || 0,
            });
          }
          break;
        }
        case 'Network.requestWillBeSent': {
          const url = p.request?.url || '';
          if (p.requestId) this._reqUrls.set(p.requestId, url);
          this.requests.push({ url, method: p.request?.method || '', type: p.type || '' });
          break;
        }
        case 'Network.responseReceived': {
          const r = p.response || {};
          const type = p.type || '';
          this.responses.push({ url: r.url || '', status: r.status || 0, type, mimeType: r.mimeType || '' });
          if (r.status >= 400 && (type === 'Script' || type === 'Stylesheet' || type === 'Document')) {
            this.badResources.push({ status: r.status, url: r.url || '', type });
          }
          break;
        }
        case 'Network.loadingFailed': {
          const type = p.type || '';
          if (type === 'Script' || type === 'Stylesheet' || type === 'Document') {
            this.badResources.push({
              status: 0,
              url: this._reqUrls.get(p.requestId) || p.requestId || '',
              type,
              error: p.errorText || '',
            });
          }
          break;
        }
        case 'Page.javascriptDialogOpening':
          this.dialogs.push({ type: p.type || '', message: p.message || '', url: p.url || '', at: Date.now() });
          break;
        default:
          break;
      }
    });
    await this.conn.send('Page.enable', {}, sid);
    await this.conn.send('Runtime.enable', {}, sid);
    await this.conn.send('Log.enable', {}, sid);
    await this.conn.send('Network.enable', {}, sid);
  }

  // -- 基础 -------------------------------------------------------
  async send(method, params = {}, timeoutMs) {
    return this.conn.send(method, params, this.sessionId, timeoutMs);
  }

  async goto(url, { timeoutMs = 60000 } = {}) {
    this.url = url;
    const r = await this.send('Page.navigate', { url }, timeoutMs);
    if (r && r.errorText) throw new Error(`导航失败 ${url}: ${r.errorText}`);
    await this.waitFor('document.readyState === "complete"', {
      timeout: timeoutMs / 1000, label: 'document.readyState=complete',
    });
  }

  async evalJs(expression) {
    const r = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true, userGesture: true,
    });
    if (r.exceptionDetails) {
      const ex = r.exceptionDetails.exception || {};
      throw new Error(`页面 JS 执行失败：${ex.description || r.exceptionDetails.text}`);
    }
    return r.result ? r.result.value : undefined;
  }

  async waitFor(expression, { timeout = 20, label = '', interval = 120 } = {}) {
    const deadline = Date.now() + timeout * 1000;
    let lastErr = '';
    while (Date.now() < deadline) {
      try {
        if (await this.evalJs(`!!(${expression})`)) return true;
      } catch (e) {
        lastErr = e.message;
      }
      await sleep(interval);
    }
    throw new Error(`等待超时 ${timeout}s${label ? `（${label}）` : ''}：${expression}${lastErr ? `\n最后一个错误：${lastErr}` : ''}`);
  }

  async count(selector) {
    return this.evalJs(`document.querySelectorAll(${JSON.stringify(selector)}).length`);
  }

  /** 等数量 >= min 并且连续 stableMs 内不掉下去（防「渲染 → 被重渲染清空」的竞态）。 */
  async waitCount(selector, min, { timeout = 30, stableMs = 350 } = {}) {
    await this.waitFor(
      `document.querySelectorAll(${JSON.stringify(selector)}).length >= ${min}`,
      { timeout, label: `${selector} >= ${min}` },
    );
    const deadline = Date.now() + timeout * 1000;
    let n = await this.count(selector);
    while (Date.now() < deadline) {
      if (n >= min) {
        await sleep(stableMs);
        const n2 = await this.count(selector);
        if (n2 >= min) return n2;
        n = n2;
      } else {
        await sleep(120);
        n = await this.count(selector);
      }
    }
    throw new Error(`${selector} 数量不稳定（最后 ${n} < ${min}）`);
  }

  async text(selector) {
    return this.evalJs(
      `(() => { const e = document.querySelector(${JSON.stringify(selector)}); return e ? e.textContent : ''; })()`,
    );
  }

  async allText(selector) {
    return this.evalJs(
      `(() => { const out = []; for (const e of document.querySelectorAll(${JSON.stringify(selector)})) out.push(e.textContent || ''); return out.join('\\n'); })()`,
    );
  }

  async styleOf(selector, prop) {
    return this.evalJs(
      `(() => { const e = document.querySelector(${JSON.stringify(selector)}); return e ? getComputedStyle(e).getPropertyValue(${JSON.stringify(prop)}) : null; })()`,
    );
  }

  async centerOf(selector, { scroll = true } = {}) {
    const box = await this.evalJs(`(() => {
      const e = document.querySelector(${JSON.stringify(selector)});
      if (!e) return null;
      ${scroll ? "e.scrollIntoView({ block: 'center', inline: 'center' });" : ''}
      const r = e.getBoundingClientRect();
      if (!r.width || !r.height) return null;
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height };
    })()`);
    if (!box) throw new Error(`元素不可见/不存在：${selector}`);
    return box;
  }

  async mouseMove(x, y) {
    await this.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'none' });
  }

  async click(selector) {
    const { x, y } = await this.centerOf(selector);
    await this.mouseMove(x, y);
    await sleep(40);
    await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', clickCount: 1 });
    await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', clickCount: 1 });
  }

  async hover(selector) {
    const { x, y } = await this.centerOf(selector);
    await this.mouseMove(x, y);
    return { x, y };
  }

  async type(selector, text) {
    await this.evalJs(`(() => {
      const e = document.querySelector(${JSON.stringify(selector)});
      if (!e) throw new Error('输入框不存在：' + ${JSON.stringify(selector)});
      e.focus();
      if (typeof e.select === 'function') e.select();
    })()`);
    await this.send('Input.insertText', { text });
  }

  async waitDialog({ timeout = 8 } = {}) {
    const seen = this.dialogs.length;
    const deadline = Date.now() + timeout * 1000;
    while (Date.now() < deadline) {
      if (this.dialogs.length > seen) return this.dialogs[seen];
      await sleep(80);
    }
    throw new Error(`等待 JS dialog 超时（${timeout}s），已记录：${JSON.stringify(this.dialogs.slice(-3))}`);
  }

  async acceptDialog(accept = true) {
    await this.send('Page.handleJavaScriptDialog', { accept });
  }

  async screenshot(path) {
    const r = await this.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
    writeFileSync(path, Buffer.from(r.data, 'base64'));
    return path;
  }

  async close() {
    try { await this.conn.send('Target.closeTarget', { targetId: this.targetId }); } catch { /* noop */ }
  }

  problemSummary() {
    const out = [];
    for (const e of this.consoleErrors) out.push(`console.${e.type}: ${e.text}${e.where ? `（${e.where}）` : ''}`);
    for (const e of this.exceptions) {
      out.push(`未捕获异常: ${e.text}${e.url ? ` @${e.url.split('/').pop()}:${e.line}:${e.column}` : ''}`);
    }
    for (const r of this.badResources) {
      out.push(`资源加载失败: ${r.type} ${r.status || r.error || ''} ${r.url}`);
    }
    return out;
  }
}
