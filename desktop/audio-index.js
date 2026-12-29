'use strict';
// 与 terrastory.library.read_audio 使用相同规则。只读本地文件，不启动后端。
const fs = require('fs');
const path = require('path');

function read(folder) {
  let data;
  try { data = JSON.parse(fs.readFileSync(path.join(folder, 'index.json'), 'utf8')); }
  catch { return null; }
  if (!Array.isArray(data?.items)) return null;
  const keys = data.expectedKeys;
  const expected = Array.isArray(keys) && keys.every(k => typeof k === 'string') ? new Set(keys) : null;
  const rows = new Map();
  for (const row of data.items) {
    if (!row || typeof row.key !== 'string' || !row.key || (expected && !expected.has(row.key))) continue;
    if (typeof row.file !== 'string' || !/^[^/:\\]+\.wav$/.test(row.file)) continue;
    try {
      const st = fs.statSync(path.join(folder, row.file));
      if (st.isFile() && st.size > 1000) rows.set(row.key, row);
    } catch { /* 文件尚未写入，或已被删除 */ }
  }
  const items = [...rows.values()];
  const duration = items.reduce((sum, row) => sum + (Number.isFinite(row.dur) ? row.dur : 0), 0);
  return { ...data, items, totalDur: Math.round(duration * 1000) / 1000, expectedTotal: expected?.size ?? null };
}

function status(folder) {
  const data = read(folder);
  return { count: data?.items.length || 0, total: data?.expectedTotal ?? null };
}

function snapshot(data) {
  const root = path.join(data, 'audio'), entries = new Map();
  let ids;
  try { ids = fs.readdirSync(root); } catch { return entries; }
  for (const id of ids) {
    const info = status(path.join(root, id));
    if (info.count) entries.set(id, info);
  }
  return entries;
}

module.exports = { read, status, snapshot };
