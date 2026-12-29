'use strict';

// 与 terrastory.portrait_assets 保持一致。只向本地播放器提供立绘 PNG，
// 不给静态资源协议开放整个 creations，也不按脸片的短文件名跨组匹配。
const fs = require('node:fs');
const path = require('node:path');
const reserved = /^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:LPT|COM)[1-9])$/i;
const filename = /^(?:assets\/)?(?:avg\/)?characters\/([A-Za-z0-9_#$-]{1,100})\/([A-Za-z0-9_#$-]{1,140})\.png$/;
const magic = Buffer.from('89504e470d0a1a0a', 'hex');
const end = Buffer.from('0000000049454e44ae426082', 'hex');

function png(file, size) {
  if (size < 45 || size > 32 * 1024 * 1024) return false;
  const fd = fs.openSync(file, 'r');
  try {
    const b = Buffer.alloc(12);
    return fs.readSync(fd, b, 0, 8, 0) === 8 && b.subarray(0, 8).equals(magic)
      && fs.readSync(fd, b, 0, 12, size - 12) === 12 && b.equals(end);
  } finally { fs.closeSync(fd); }
}

function findPortrait(root, rel) {
  const match = filename.exec(rel);
  if (!match) return undefined; // 非立绘资源继续走原有索引。
  const [, group, stem] = match;
  if (reserved.test(group) || reserved.test(stem)) return null;
  const pack = path.basename(root) === 'app' && fs.existsSync(path.join(root, '..', 'runtime', 'python'));
  const home = pack ? path.dirname(root) : root;
  const candidates = [
    [path.join(root, 'data'), 'assets'],
    [home, 'creations', 'assets'],
    [home, 'creations', 'expressions'],
  ];
  for (const [base, ...dirs] of candidates) {
    let file = base;
    try {
      let stat;
      for (const part of [...dirs, 'characters', group, stem + '.png']) {
        file = path.join(file, part);
        stat = fs.lstatSync(file, { throwIfNoEntry: false });
        if (!stat || stat.isSymbolicLink()) break;
      }
      if (stat?.isFile() && png(file, stat.size)) return file;
    } catch { /* 损坏或正在替换的文件可从下一个缓存根读取。 */ }
  }
  return null;
}

module.exports = { findPortrait };
