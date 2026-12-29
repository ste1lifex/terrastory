// node tests/test_sim_decisions.mjs
// 只用合成脚本。沿用实际 Timer、txt_next、Decision、Predicate 和选项点击处理。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';
import vm from 'node:vm';

class Element {
  children = [];
  style = {};
  classList = { add() {}, remove() {}, toggle() {} };
  attrs = new Map();
  get firstElementChild() { return this.children[0]; }
  setClear() { this.children = []; }
  show() { this.hidden = false; }
  hide() { this.hidden = true; }
  setShow() { this.show(); }
  setHide() { this.hide(); }
  setAttribute(key, value) { this.attrs.set(key, String(value)); }
  getAttribute(key) { return this.attrs.get(key) ?? null; }
  append(child) { child.parentElement = this; this.children.push(child); }
  addEventListener(type, fn) { if (type === 'click') this.onClick = fn; }
  closest(sel) { return sel === '.' + this.className ? this : null; }
  click() {
    const ev = { target: this };
    this.parentElement?.onClick?.(ev);
    this.onClick(ev);
  }
  querySelectorAll() { return []; }
}

const nodes = new Map();
function byId(id) {
  if (id === 'dialog_audio') return null;
  if (!nodes.has(id)) nodes.set(id, new Element());
  return nodes.get(id);
}
const choice = '[Decision(options="A;B",values="1;2")]';
const lines = [
  choice, '[Predicate(references="1")]', choice, '[Predicate]',
  choice, 'X', 'Y',
];
const system = {
  user: {}, stats: { click: true }, flag: { respond: 0, skip: 0 },
  decision: { mode: false, select: 1 }, skipnode: {}, multi: { check() {}, reset() {} },
  txt: { index: 0, max: lines.length, init() {}, delay: { word: 2, per: 1, common: 1 } },
};
const c = vm.createContext({
  URLSearchParams, location: { search: '' },
  setTimeout, clearTimeout, clearInterval, setInterval: (...args) => setInterval(...args).unref(),
  document: {
    getElementById: byId, createElement: () => new Element(), addEventListener() {},
    getElementsByClassName: () => [byId('header')],
  },
  system, data: { txt: lines, audio: {} }, pos_multiply: 1, wait_trigger: 150, scenario: {},
  $: () => ({ length: 0, attr() {} }),
});
c.window = c;
function load(file) {
  const url = new URL('../web/sim/' + file, import.meta.url);
  vm.runInContext(readFileSync(url, 'utf8'), c, { filename: file });
}
load('engine-1.js');
load('engine-2.js');
// 宿主页的参数解析器这里只需处理合成脚本里的带引号键值。
vm.runInContext(String.raw`
  String.prototype.toObject = function () {
    return Object.fromEntries(Array.from(this.matchAll(/(\w+)="([^"]*)"/g), m => [m[1], m[2]]));
  };
`, c);
c.fun_msg = c.fun_playback = () => {};
c.timer = new c.Timer();
load('sim-ui.js');

const ui = c.__SIM_UI__;
const menu = byId('sys_decision');
function pending(line) {
  assert.equal(ui.state().replay, null);
  assert.equal(system.txt.index, line + 1);
  assert.equal(menu.hidden, false);
  assert.equal(system.stats.click, false);
  assert.equal(system.flag.respond, 1);
  assert.equal(system.flag.skip, 0);
  assert.equal(c.timer.isFake('auto'), false);
  assert.match(byId('ts_note').textContent, /选择/);
}
async function land(line) {
  assert.equal(ui.seek(line), true);
  for (let i = 0; i < 100 && ui.state().replay; i++) await sleep(5);
  assert.equal(ui.trace().at(-1).why, 'landed');
  assert.equal(system.txt.index, line + 1);
  assert.equal(system.flag.respond, 0);
  assert.equal(system.stats.click, true);
  assert.equal(menu.hidden, true);
}

try {
  ui.seek(6);
  pending(0);
  assert.equal(ui.trace().at(-1).why, 'decision');
  assert.equal(ui.next(), false);
  assert.equal(ui.seek(6), false);
  pending(0);
  menu.children[1].click();              // 跳过未选中的分支，第 2 行没有真的弹出
  pending(4);
  menu.children[0].click();
  await land(5);
  await land(5);                         // 重建时按原路线走
  assert.equal(byId('playback_result').children.length, 2);
  ui.seek(0);                            // 回到已答选项并改选
  pending(0);
  menu.children[0].click();
  pending(2);
  menu.children[1].click();
  pending(4);                            // 旧路线的第 4 行答案不再生效
  menu.children[1].click();
  await land(6);
  await land(5);
  assert.equal(system.decision.select, 2);
  assert.equal(byId('playback_result').children.length, 3);
  c.fun_setting('reset');                // 真正重开剧情应清理会话记录
  system.stats.auto = true;
  ui.seek(6);
  pending(0);
  assert.equal(byId('playback_result').children.length, 0);
  assert.equal(system.stats.auto, true);
  assert.ok(!c.timer.hasTimer('auto'));
  menu.children[1].click();
  pending(4);
  assert.ok(!c.timer.hasTimer('auto'));
  menu.children[1].click();
  assert.ok(c.timer.isTimer('auto'));
  console.log('OK: pending decision, replay, predicate, reselection, reset, auto');
} finally {
  c.timer.clearAll();
}
