/**
 * B. 前端页面测试（真浏览器 + CDP）。
 *
 *    node tests/test_ui.mjs --base-url http://127.0.0.1:PORT [--artifacts DIR] [--keep]
 *
 * 覆盖 5 个页面：index.html#/、#/read/<id>、#/play、gen.html、search.html。
 * 判定标准：页面真的渲染出内容、关键交互能做、Runtime 层零 console error /
 * 零未捕获异常（v0.1.0 的 `box is not defined` 就是这一层漏掉的）。
 * 演出页还会真点进 web/sim/host.html，确认浏览器模式能拿到 sim-data / 剧本 / 引擎。
 *
 * 章节/数量都从 /api/boot、/api/scene、/api/cast 动态取，不硬编码 id。
 *
 * 退出码：0 全过 / 1 有失败 / 3 没有浏览器（跳过）。
 * 最后打印一行 `##TS_UI_RESULT##{json}` 给 run_all.py 汇总。
 * 临时 Chrome 用户目录默认删除；`--keep` 时保留。
 */
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as sleep } from 'node:timers/promises';

import { findChrome, launchBrowser } from './ui/cdp.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const key = a.slice(2);
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith('--')) { out[key] = next; i++; } else out[key] = true;
    }
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
const BASE = String(args['base-url'] || process.env.TS_BASE_URL || '').replace(/\/+$/, '');
const ARTIFACTS = resolve(args.artifacts || join(ROOT, 'tests', '_artifacts', 'ui'));
const KEEP = !!args.keep;

const CTX = {};
const cases = [];
let currentBrowser = null;

function log(msg) {
  process.stdout.write(msg + '\n');
}

function record(name, ok, detail = '', { skipped = false } = {}) {
  const pass = skipped ? true : ok;
  cases.push({ name, ok: pass, skipped, detail });
  const tag = skipped ? '[SKIP]' : ok ? '[PASS]' : '[FAIL]';
  log(`${tag} ${name}${detail ? `  — ${detail}` : ''}`);
}

class SkipCase extends Error {}

function skip(reason) {
  throw new SkipCase(reason);
}

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

async function check(name, fn) {
  try {
    await fn();
    record(name, true);
    return true;
  } catch (e) {
    if (e instanceof SkipCase) {
      record(name, true, e.message, { skipped: true });
      return true;
    }
    record(name, false, (e && e.message) || String(e));
    return false;
  }
}

function pageProblems(page) {
  const problems = [];
  for (const e of page.consoleErrors) problems.push(`console.${e.type}: ${e.text}${e.where ? `（${e.where}）` : ''}`);
  for (const e of page.exceptions) {
    problems.push(`未捕获异常: ${e.text}${e.url ? ` @${e.url.split('/').pop()}:${e.line}:${e.column}` : ''}`);
  }
  for (const r of page.badResources) {
    problems.push(`资源加载失败: ${r.type} ${r.status || r.error || ''} ${r.url}`);
  }
  return problems;
}

// 浏览器/产品都属正常的网络 404：
//  - /favicon.ico：Chrome 对没声明 icon 的页面自动请求（host.html 没写 icon）
//  - /api/audio/<scene>/index.json：这一章本来没配音，sim-voice.js 拿到 404 后
//    优雅关闭配音（Electron 的 tstory://local 同样是 404）
const BENIGN_LOG = [/\/favicon\.ico$/, /\/api\/audio\/[^/]+\/index\.json$/];

function dumpConsole(page, slug) {
  const lines = [];
  lines.push(`# ${slug} ${page.url || ''}`);
  lines.push(`consoleErrors=${page.consoleErrors.length} exceptions=${page.exceptions.length} logErrors=${page.logEntries.length} badResources=${page.badResources.length}`);
  for (const e of page.consoleErrors) lines.push(`[console.${e.type}] ${e.text} ${e.where || ''}`);
  for (const e of page.exceptions) lines.push(`[exception] ${e.text} @${e.url}:${e.line}:${e.column}\n${e.stack}`);
  for (const e of page.logEntries) lines.push(`[log.${e.source}] ${e.text} ${e.url || ''}`);
  for (const r of page.badResources) lines.push(`[resource] ${r.type} ${r.status || r.error} ${r.url}`);
  return lines.join('\n');
}

async function scenario(slug, url, fn, { needsBoot = true } = {}) {
  log(`\n--- ${slug} ${url}`);
  let page = null;
  const startIdx = cases.length;
  try {
    page = await currentBrowser.newPage();
    await page.goto(url);
    if (needsBoot) {
      await page.waitFor(
        `document.body && !document.body.classList.contains('view-boot')`,
        { timeout: 90, label: '页面 boot 完成' },
      ).catch(() => { /* 具体用例会再等自己的选择器 */ });
    }
    await fn(page);
  } catch (e) {
    record(`${slug} · 打开页面`, false, (e && e.message) || String(e));
  } finally {
    if (page) {
      await check(`${slug} · console 零 error`, async () => {
        const problems = pageProblems(page);
        dumpConsole(page, slug);
        assert(problems.length === 0, `${problems.length} 条问题：\n${problems.join('\n')}`);
      });
      await check(`${slug} · 无 4xx 网络日志`, async () => {
        const bad = page.logEntries.filter((e) => !BENIGN_LOG.some((re) => re.test(e.url || '')));
        const entries = bad.slice(0, 8).map((e) => `${e.source}: ${e.text} ${e.url}`);
        assert(bad.length === 0, `console 里有 ${bad.length} 条网络 error：\n${entries.join('\n')}`);
      });
      const scenarioFailed = cases.slice(startIdx).some((c) => !c.ok);
      if (scenarioFailed) {
        mkdirSync(ARTIFACTS, { recursive: true });
        let shotErr = '';
        try {
          await page.screenshot(join(ARTIFACTS, `${slug}.png`));
        } catch (e) {
          shotErr = `\n[screenshot 失败] ${(e && e.message) || e}`;
        }
        writeFileSync(join(ARTIFACTS, `${slug}.console.log`), dumpConsole(page, slug) + shotErr + '\n', 'utf8');
      }
      await page.close();
    }
  }
}

// ------------------------------------------------------------------ 数据上下文
async function fetchJson(url, opt) {
  const r = await fetch(url, opt);
  if (!r.ok) throw new Error(`HTTP ${r.status} ${url}`);
  return r.json();
}

const postJson = (url, body) => fetchJson(url, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body || {}),
});

const enc = encodeURIComponent;

function stripRich(s) {
  return String(s || '')
    .replace(/<p=\d+>/gi, '\n')
    .replace(/<\/>/g, '')
    .replace(/<\/?(?:color|b|i|u|s|size|p|link|material|alpha|quad|sprite)\b[^<>]*>/gi, '');
}

function pickText(line, lang = 'zh') {
  const v = line[lang];
  return stripRich(v || line[lang] || line.zh || line.tw || line.en || line.ja || line.ko || '');
}

// 和 web/app.js viewReader 的过滤口径一致：
//   .line        = 有 zh/en 文本或 choice 选项的行
//   .line-text   = 其中非 choice 的行（choice 行渲染成 .choice-list）
function lineCounts(lines) {
  const total = (lines || []).filter(
    (l) => pickText(l, 'zh') || pickText(l, 'en') || (l.type === 'choice' && (l.options || []).length),
  );
  return {
    total: total.length,
    text: total.filter((l) => l.type !== 'choice').length,
    choice: total.filter((l) => l.type === 'choice').length,
  };
}

function firstStoryAsset(lines) {
  for (const l of lines || []) {
    const a = l.source && l.source.asset;
    if (a) return a;
  }
  return '';
}

async function buildContext() {
  CTX.boot = await fetchJson(`${BASE}/api/boot`);
  CTX.entries = CTX.boot.catalog || [];
  if (!CTX.entries.length) throw new Error('/api/boot 的 catalog 是空的');

  // 正文页：挑第一个有足够正文的已镜像章节
  CTX.read = null;
  for (const e of CTX.entries.filter((x) => x.hasScene).slice(0, 10)) {
    const sc = await fetchJson(`${BASE}/api/scene/${enc(e.id)}`);
    const counts = lineCounts(sc.lines || []);
    if (counts.text > 10) { CTX.read = { entry: e, scene: sc, counts }; break; }
  }
  if (!CTX.read) throw new Error('目录里找不到「正文行数 > 10」的章节');

  CTX.readCast = await postJson(`${BASE}/api/cast/${enc(CTX.read.entry.id)}`, {});

  // 演出宿主页：既要 hasMedia（列表里有），又要能拿到剧本文本（host 会读 story/<asset>.txt）
  CTX.stage = null;
  for (const e of CTX.entries.filter((x) => x.hasMedia && x.hasScene).slice(0, 150)) {
    const sc = await fetchJson(`${BASE}/api/scene/${enc(e.id)}`);
    const asset = firstStoryAsset(sc.lines);
    if (!asset) continue;
    const storyUrl = `${BASE}/data/story/${asset.split('/').map(enc).join('/')}.txt`;
    const r = await fetch(storyUrl, { method: 'HEAD' });
    if (r.ok) { CTX.stage = { entry: e, asset, storyUrl }; break; }
  }

  // 生成页：左侧树渲染的是「第一个分类」，默认展开
  const cat0 = CTX.entries[0].category;
  const first = CTX.entries.find((x) => x.category === cat0 && x.hasScene);
  if (!first) throw new Error('第一个分类里没有已镜像章节');
  CTX.gen = {
    id: first.id,
    treeCount: CTX.entries.filter((x) => x.category === cat0 && x.hasScene).length,
    cast: await postJson(`${BASE}/api/cast/${enc(first.id)}`, {}),
  };

  // 搜索：用正常章里像人名的说话人当关键词
  CTX.search = { query: '' };
  const speakers = (CTX.readCast.speakers || []).filter((s) => !s.narration);
  for (const s of speakers) {
    const name = (s.speaker || '').trim();
    if (name.length >= 2) { CTX.search.query = name; break; }
  }
  if (!CTX.search.query) {
    const line = (CTX.read.scene.lines || []).find((l) => (l.zh || '').trim().length >= 2);
    if (line) CTX.search.query = line.zh.trim().slice(0, 2);
  }
  CTX.pinyin = (CTX.readCast.voiceOptions || []).some((v) => v.name === '刻俄柏');
}

// ------------------------------------------------------------------ 用例
async function caseCatalog() {
  const url = `${BASE}/index.html#/`;
  await scenario('catalog', url, async (page) => {
    const expected = CTX.entries.length;
    await check('目录页 · 章节条目数量与 /api/boot 一致', async () => {
      const n = await page.waitCount('.chap', 1, { timeout: 60 });
      assert(n === expected, `.chap 有 ${n} 个，/api/boot 有 ${expected} 条`);
      return n;
    });
    await check('目录页 · 分类标题渲染', async () => {
      const cats = new Set(CTX.entries.map((e) => e.category));
      const n = await page.count('.cat-title');
      assert(n > 0 && n === cats.size, `.cat-title 有 ${n} 个，目录里有 ${cats.size} 个分类`);
    });
    await check('目录页 · 统计/导航就绪', async () => {
      const nav = (await page.text('#navStat')).trim();
      assert(/HTTP|LOCAL/.test(nav), `#navStat=${JSON.stringify(nav)}`);
      const count = (await page.text('#scount')).trim();
      assert(/\d/.test(count), `#scount=${JSON.stringify(count)}`);
    });
  });
}

async function caseRead() {
  const url = `${BASE}/index.html#/read/${enc(CTX.read.entry.id)}`;
  await scenario('read', url, async (page) => {
    await check('文本页 · 正文段落数与接口一致', async () => {
      const n = await page.waitCount('.line-text', 1, { timeout: 60 });
      const expected = CTX.read.counts;
      assert(n === expected.text, `.line-text 有 ${n} 个，接口口径应为 ${expected.text} 个`);
      const lines = await page.count('.line');
      assert(lines === expected.total, `.line 有 ${lines} 个，接口口径应为 ${expected.total} 个`);
      const choices = await page.count('.line.choice');
      assert(choices === expected.choice, `.line.choice 有 ${choices} 个，应为 ${expected.choice} 个`);
      return n;
    });
    await check('文本页 · 标题是章节标题', async () => {
      const t = (await page.text('.reader-title')).trim();
      assert(t.length > 0, '.reader-title 是空的');
    });
    await check('文本页 · 渲染文本没有富文本标签', async () => {
      const text = await page.allText('.lines');
      assert(!/<color=/i.test(text), `渲染文本里残留 <color=：${text.slice(0, 300)}`);
      assert(!/<p=\d+/i.test(text), `渲染文本里残留 <p=N>：${text.slice(0, 300)}`);
    });
  });
}

async function casePlay() {
  const url = `${BASE}/index.html#/play`;
  await scenario('play', url, async (page) => {
    const expected = CTX.entries.filter((e) => e.hasMedia).length;
    await check('演出页 · 列表数量与 /api/boot 一致', async () => {
      const n = await page.waitCount('.pl-row', 1, { timeout: 60 });
      assert(n === expected, `.pl-row 有 ${n} 个，/api/boot 有 ${expected} 个 hasMedia 章节`);
      return n;
    });
    await check('演出页 · 提供 __tsSimHostUrl 入口', async () => {
      const kind = await page.evalJs('typeof window.__tsSimHostUrl');
      assert(kind === 'function', `typeof __tsSimHostUrl = ${kind}`);
      const u = await page.evalJs(`window.__tsSimHostUrl(${JSON.stringify(CTX.entries[0].id)})`);
      assert(typeof u === 'string' && u.includes('sim/host.html'), `返回值不像宿主页地址：${u}`);
      assert(u.includes('scene='), `入口 URL 没带 scene 参数：${u}`);
    });
    if (!CTX.stage) {
      await check('演出页 · 点章节进入宿主页（浏览器模式）', async () => {
        skip('目录里找不到「既有演出数据、又有剧本文本」的章节，跳过宿主页联调');
      });
      return;
    }
    await check('演出页 · 点章节进入宿主页并真的加载出引擎', async () => {
      const id = CTX.stage.entry.id;
      // 启动遮罩有 0.7s 淡出，淡出期间仍有命中区域；等它真的 hidden 再点
      await page.waitFor(
        `window.getComputedStyle(document.getElementById('boot')).visibility === 'hidden'`,
        { timeout: 15, label: '启动遮罩隐藏' },
      );
      await page.click(`.pl-row[data-play-id="${id}"]`);
      await page.waitFor('location.pathname.endsWith("/sim/host.html")', { timeout: 30, label: '进入 host.html' });
      await page.waitFor('typeof window.__SIM_READY__ !== "undefined"', { timeout: 30, label: '__SIM_READY__' });
      await page.evalJs(
        "window.__SIM_READY__.then(r => { window.__TS_SIM_OK__ = r; }).catch(e => { window.__TS_SIM_ERR__ = String(e && e.message || e); })",
      );
      // 等就绪 / 失败；成功标志是 ts_boot 被移除
      const deadline = Date.now() + 120000;
      let status = '';
      while (Date.now() < deadline) {
        status = await page.evalJs(`(() => {
          if (window.__TS_SIM_ERR__) return 'err:' + window.__TS_SIM_ERR__;
          if (window.__TS_SIM_OK__) return 'ok';
          const b = document.getElementById('ts_boot');
          if (!b) return 'ok';
          const t = b.textContent || '';
          if (t.includes('启动失败')) return 'err:' + t.slice(0, 300);
          return '';
        })()`);
        if (status === 'ok' || String(status).startsWith('err:')) break;
        await sleep(300);
      }
      assert(status === 'ok', `宿主页没起来：${status || '120s 超时'}`);
      const ok = await page.evalJs('({scene: window.__SIM_SCENE__, system: !!window.system, stage: !!document.getElementById("sim_stage"), boot: !!document.getElementById("ts_boot")})');
      assert(ok.scene === id, `__SIM_SCENE__=${ok.scene}，期望 ${id}`);
      assert(ok.system, 'window.system 不存在（引擎没跑起来）');
      assert(ok.stage, '#sim_stage 不存在');
      assert(!ok.boot, '#ts_boot 还在（页面没完成启动）');

      const want = [
        ['/data/sim/sim-data.json', 'sim-data'],
        [CTX.stage.asset ? `/data/story/${CTX.stage.asset}.txt` : '', 'story'],
        [`/data/library/scene/${id}.json`, 'scene'],
      ];
      for (const [wantUrl, label] of want) {
        if (!wantUrl) continue;
        const hit = page.responses.find((r) => r.url.endsWith(wantUrl));
        assert(hit, `没有观察到 ${label} 响应：${wantUrl}`);
        assert(hit.status === 200, `${label} 响应 ${hit.status}：${wantUrl}`);
      }
    });
  });
}

async function caseGen() {
  const url = `${BASE}/gen.html`;
  await scenario('gen', url, async (page) => {
    await check('生成页 · 左侧章节树渲染（第一个分类）', async () => {
      const n = await page.waitCount('.tree-chap', 1, { timeout: 60 });
      assert(n === CTX.gen.treeCount, `.tree-chap 有 ${n} 个，第一个分类应为 ${CTX.gen.treeCount} 个`);
      const firstId = await page.evalJs("document.querySelector('.tree-chap').dataset.id");
      assert(firstId === CTX.gen.id, `第一个章节是 ${firstId}，期望 ${CTX.gen.id}`);
      return n;
    });
    await check('生成页 · 点章节后角色行渲染', async () => {
      await page.click('.tree-chap');
      const n = await page.waitCount('.cast-row', 1, { timeout: 60 });
      const expected = (CTX.gen.cast.speakers || []).length;
      assert(n === expected, `.cast-row 有 ${n} 个，/api/cast 有 ${expected} 个说话人（renderCastRows 没跑起来？）`);
      const title = (await page.text('.panel-title')).trim();
      assert(title.length > 0, '.panel-title 是空的');
      return n;
    });
    await check('生成页 · 关键控件存在', async () => {
      for (const sel of ['#genBtn', '#cancelBtn', '#delAudio']) {
        const n = await page.count(sel);
        assert(n === 1, `${sel} 数量 = ${n}`);
      }
      const redo = await page.count('.row-redo');
      assert(redo > 0, '.row-redo 一个都没有');
    });
    await check('生成页 · 角色行 hover 出现「重配」（opacity 0 → 1）', async () => {
      const before = (await page.styleOf('.row-redo', 'opacity')).trim();
      assert(before === '0', `hover 前 .row-redo opacity = ${before}（应为 0）`);
      await page.hover('.cast-row');
      await sleep(400);
      const after = (await page.styleOf('.row-redo', 'opacity')).trim();
      assert(after === '1', `hover 后 .row-redo opacity = ${after}（应为 1）`);
    });
    await check('生成页 · 删除本章配音：弹 confirm → 取消 → 不发请求', async () => {
      const sceneId = await page.evalJs('(window.__tsGen && window.__tsGen.state && window.__tsGen.state.sceneId) || ""');
      const deleteBefore = page.requests.filter((r) => r.method === 'DELETE' && r.url.includes('/api/audio/')).length;
      const errBefore = page.consoleErrors.length;
      // confirm() 会阻塞渲染进程，mouseReleased 的 CDP 回执要等对话框处理后才回来
      const { x, y } = await page.centerOf('#delAudio');
      await page.mouseMove(x, y);
      await page.send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', clickCount: 1 });
      const released = page
        .send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', clickCount: 1 })
        .catch(() => null);
      const dlg = await page.waitDialog({ timeout: 10 });
      try {
        assert(/删除/.test(dlg.message), `confirm 文案不对：${dlg.message.slice(0, 200)}`);
        assert(
          sceneId && dlg.message.includes(sceneId),
          `confirm 文案没有当前章节 id（${sceneId}）：${dlg.message.replace(/\\n/g, ' / ').slice(0, 300)}`,
        );
      } finally {
        await page.acceptDialog(false);   // 无论断言是否通过，都点「取消」关掉对话框
        await released;
      }
      await sleep(600);
      const deleteAfter = page.requests.filter((r) => r.method === 'DELETE' && r.url.includes('/api/audio/')).length;
      assert(deleteAfter === deleteBefore, `取消后仍发出了 DELETE（${deleteBefore} → ${deleteAfter}）`);
      assert(page.consoleErrors.length === errBefore, '取消 confirm 后出现了新的 console error');
      const rows = await page.count('.cast-row');
      assert(rows > 0, '取消后角色行消失了');
    });
  });
}

async function caseSearch() {
  const url = `${BASE}/search.html`;
  await scenario('search', url, async (page) => {
    if (!CTX.search.query) {
      await check('搜索页 · 关键词检索有结果', async () => { skip('这一章里找不到可搜索的说话人/台词，跳过'); });
      return;
    }
    await check(`搜索页 · 输入「${CTX.search.query}」有结果`, async () => {
      await page.waitFor("!!document.querySelector('#q')", { timeout: 60, label: '#q' });
      await page.waitFor(
        "!!window.__tsSearch && !(document.querySelector('#filterNote')||{}).textContent.includes('索引载入中')",
        { timeout: 60, label: 'search 页初始化' },
      );
      await page.type('#q', CTX.search.query);
      await page.waitFor(
        `document.querySelectorAll('.result').length > 0 && document.querySelector('#qstat').textContent.includes('处 ·')`,
        { timeout: 30, label: '搜索结果渲染完成' },
      );
      const n = await page.count('.result');
      const text = await page.allText('#results');
      assert(n > 0, `.result 只有 ${n} 个`);
      assert(text.includes(CTX.search.query), `结果里没有「${CTX.search.query}」：${text.slice(0, 300)}`);
      return n;
    });
    await check('搜索页 · 输入「克恩伯」出现「你说的可能是 … 刻俄柏」', async () => {
      if (!CTX.pinyin) skip('voiceOptions 里没有「刻俄柏」，跳过拼音 UX 用例');
      await page.evalJs(`(() => { const e = document.querySelector('#q'); e.focus(); e.select(); })()`);
      await page.send('Input.insertText', { text: '克恩伯' });
      await page.waitFor(
        `(() => { const e = document.querySelector('.pn-suggest'); return !!(e && e.textContent.includes('克恩伯') && e.textContent.includes('刻俄柏')); })()`,
        { timeout: 30, label: '.pn-suggest 含克恩伯/刻俄柏' },
      );
      const text = await page.allText('.pn-suggest');
      assert(text.includes('你说的可能是'), `建议块文本不对：${text.slice(0, 300)}`);
      const first = await page.text('.pn-item');
      assert(first.includes('刻俄柏'), `首条建议不是刻俄柏：${first}`);
    });
  });
}

// ------------------------------------------------------------------ 主流程
if (!BASE) {
  console.error('缺少 --base-url（或 TS_BASE_URL）');
  process.exit(2);
}

const chrome = findChrome();
if (!chrome) {
  log('[SKIP] 没有找到 Chrome/Chromium/Edge，跳过前端页面测试（设 TS_CHROME 指到浏览器可执行文件）');
  log('##TS_UI_RESULT##' + JSON.stringify({
    ok: true, skipped: true, reason: 'no-browser', total: 0, passed: 0, failed: 0, skippedCases: 0, cases: [],
  }));
  process.exit(3);
}

mkdirSync(ARTIFACTS, { recursive: true });
log(`[ui] chrome = ${chrome}`);
log(`[ui] base   = ${BASE}`);
log(`[ui] chrome profile 保留 = ${KEEP ? '是（--keep）' : '否'}`);

let hardFailure = null;
let profileCleaned = false;
let chromeExited = false;
let profileDir = '';
try {
  currentBrowser = await launchBrowser({ chrome, keepProfile: KEEP });
  profileDir = currentBrowser.profile;
  await buildContext();
  log(`[ui] 正文章 = ${CTX.read.entry.id}（${CTX.read.counts.text} 段正文 / ${CTX.read.counts.total} 行）`);
  log(`[ui] 演出章 = ${CTX.stage ? CTX.stage.entry.id : '(未找到可联调的章节)'}`);
  log(`[ui] 生成章 = ${CTX.gen.id}（${CTX.gen.treeCount} 章 / ${(CTX.gen.cast.speakers || []).length} 说话人）`);
  log(`[ui] 搜索词 = ${CTX.search.query || '(无)'}；拼音刻俄柏 = ${CTX.pinyin}`);

  // 顺序跑：并发开多个 tab 时后台 tab 的输入/悬停偶发不稳，闸门要确定性
  const runners = {
    catalog: caseCatalog,
    read: caseRead,
    play: casePlay,
    gen: caseGen,
    search: caseSearch,
  };
  const only = args.only ? String(args.only).split(',').map((s) => s.trim()).filter(Boolean) : null;
  for (const [name, run] of Object.entries(runners)) {
    if (only && !only.includes(name)) continue;
    await run();
  }
} catch (e) {
  hardFailure = (e && e.stack) || String(e);
  record('UI 测试基础设施', false, String((e && e.message) || e));
} finally {
  if (currentBrowser) {
    try { await currentBrowser.close(); } catch (e) {
      record('UI 测试基础设施 · 关闭浏览器', false, (e && e.message) || String(e));
    }
    profileCleaned = currentBrowser.profileCleaned;
    chromeExited = currentBrowser.chromeExited;
    if (KEEP) log(`[ui] Chrome 临时目录已保留：${profileDir}`);
    else log(`[ui] Chrome 临时目录已清理 = ${profileCleaned}`);
  }
}

const failed = cases.filter((c) => !c.ok);
const skippedCases = cases.filter((c) => c.skipped).length;
const passed = cases.length - failed.length - skippedCases;
const result = {
  ok: failed.length === 0 && !hardFailure,
  skipped: false,
  chrome,
  base: BASE,
  total: cases.length,
  passed,
  failed: failed.length,
  skippedCases,
  cases,
  artifacts: ARTIFACTS,
  chromeProfile: profileDir,
  profileCleaned: KEEP ? null : profileCleaned,
  chromeExited,
  keepProfile: KEEP,
};
if (hardFailure) result.hardFailure = hardFailure;
log(`\n[ui] ${passed}/${cases.length - skippedCases} 通过` +
    `${skippedCases ? `，${skippedCases} 跳过` : ''}` +
    `${failed.length ? `，${failed.length} 失败` : ''}`);
log('##TS_UI_RESULT##' + JSON.stringify(result));
process.exit(result.ok ? 0 : 1);
