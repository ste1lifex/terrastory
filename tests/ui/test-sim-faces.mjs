// 无浏览器、无网络。手动决定图片返回顺序，验证真实演出模块的换脸与失败恢复。
import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';

globalThis.window = {};
const pending = [];
globalThis.Image = class {
  naturalWidth = 800;
  naturalHeight = 600;
  set src(url) { this.url = url; pending.push(this); }
};
await import('../../web/sim/sim-faces.js');
const faces = window.TerraStoryFaces;
const rect = { x: 30, y: 40, w: 70, h: 80 };
const group = { mode: 'face_overlay', base: 'a/a$2', faceRect: rect };
const variant = n => ({ group: 0, name: 'a_' + n, face: 'a/' + n + '$2' });
faces.index(JSON.stringify({ a: { groups: [group], array: [variant(1), variant(2), variant(3),
  { ...variant(4), face: 'other/4' }, { ...variant(5), image: 'a/full' }] } }), '/asset/');
for (const key of ['a_4', 'a_5', 'unknown']) assert.equal(faces.tag(key, 'body'), 'body');
const paint = [];
const slot = {};
const draw = n => faces.draw(slot, faces.tag('a_' + n, 'body'), (body, apply) => {
  const calls = [body.url];
  apply({
    save() {}, restore() {},
    scale: (x, y) => calls.push([x, y]),
    clearRect: (...args) => calls.push(args),
    drawImage: (img, ...args) => calls.push([img.url, ...args]),
  }, 400, 300);
  paint.push(calls);
});
const finish = async (url, ok = true) => {
  const index = pending.findIndex(i => i.url === url);
  assert.notEqual(index, -1, url);
  const [img] = pending.splice(index, 1);
  if (ok) img.onload();
  else img.onerror();
  await setImmediate();
};
const url = n => '/asset/characters/a/' + n + '%242.png';
draw(1);
await finish('body');
assert.deepEqual(paint, [['body']]);
draw(2);
await finish(url(2));
await finish('body');
await finish(url(1));
assert.equal(paint.length, 2);
assert.deepEqual(paint.at(-1), ['body', [0.5, 0.5], [30, 40, 70, 80], [url(2), 30, 40, 70, 80]]);
draw(3);
await finish(url(3), false);
await finish('body');
assert.deepEqual(paint.at(-1), ['body']);
draw(3);
await finish('body');
await finish(url(3));
assert.equal(paint.at(-1).at(-1)[0], url(3));
assert.equal(pending.length, 0);
