'use strict';
// 与 terrastory.library 一致。启动只核对目录项和可选清单，避免读取所有正文和演出。
const fs = require('node:fs');
const path = require('node:path');

function files(folder) {
  try { return fs.readdirSync(folder).filter(name => name.endsWith('.json')); }
  catch { return []; }
}

function available(file, size) {
  try {
    const st = fs.statSync(file);
    return st.isFile() && st.size > 0 && (size === undefined || size === st.size);
  } catch { return false; }
}

function snapshot(data) {
  const root = path.join(data, 'library');
  let records;
  try { records = JSON.parse(fs.readFileSync(path.join(root, '_chapter_files.json'), 'utf8')); }
  catch { /* 旧镜像或校验清单损坏，仍可按原方式读取。 */ }
  function record(id) {
    const row = records?.[id];
    if (row && (row.size === undefined || (Number.isInteger(row.size) && row.size >= 0)) &&
        (row.mediaSize === undefined || (Number.isInteger(row.mediaSize) && row.mediaSize >= 0)) &&
        (row.script === undefined || typeof row.script === 'string')) return row;
    return {};
  }
  const scenes = new Set();
  for (const name of files(path.join(root, 'scene'))) {
    const id = name.slice(0, -5);
    if (available(path.join(root, 'scene', name), record(id).size)) scenes.add(id);
  }
  const sim = available(path.join(data, 'sim', 'sim-data.json'));
  const media = new Map();
  for (const name of files(path.join(root, 'media'))) {
    const id = name.split('.')[0];
    const info = record(id);
    const tracked = info.media === name;
    const file = path.join(root, 'media', name);
    if (!scenes.has(id) || (tracked && info.pending) || !available(file, tracked ? info.mediaSize : undefined)) continue;
    if (tracked && id.startsWith('ak_')) {
      if (!sim) continue;
      const asset = info.script;
      if (asset && (!/^(?:activities|obt)\/[\p{L}\p{N}_-]+(?:\/[\p{L}\p{N}_-]+)*$/u.test(asset) ||
          !available(path.join(data, 'story', asset + '.txt')))) continue;
    }
    media.set(id, file);
  }
  return { scenes, media };
}

module.exports = { snapshot };
