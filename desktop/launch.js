#!/usr/bin/env node
/**
 * 跨平台启动器。
 *
 * 为什么不用 `electron .`：
 *   本机（Windows）实测，cwd 恰好是 desktop/ 时 Electron 33 会在启动瞬间
 *   以 STATUS_BREAKPOINT(0x80000003) 硬崩，且不产生任何输出；同样的文件
 *   放到别的目录、或以 desktop/ 的子目录为 cwd 都正常。根因未定位，
 *   表现为「这个具体路径」的本地问题。
 *
 * 规避方式（对任何平台都无害）：
 *   - cwd 设为仓库根
 *   - app 路径传绝对路径
 *   - 剥离 ELECTRON_RUN_AS_NODE（有些环境会注入，Electron 会退化成 node）
 *
 * 这个脚本不改变任何应用行为，只是让「启动方式」更稳。
 */
'use strict';

const path = require('node:path');
const { spawn } = require('node:child_process');

const APP_DIR = __dirname;
const ROOT = path.resolve(APP_DIR, '..');

function electronBinary() {
  // 官方 electron 包：运行时返回可执行文件绝对路径
  try {
    const p = require('electron');
    if (typeof p === 'string' && p) return p;
  } catch { /* 退回下面的推断 */ }
  // 兜底：按平台推断 node_modules/electron/dist
  const dist = path.join(APP_DIR, 'node_modules', 'electron', 'dist');
  if (process.platform === 'win32') return path.join(dist, 'electron.exe');
  if (process.platform === 'darwin') return path.join(dist, 'Electron.app', 'Contents', 'MacOS', 'Electron');
  return path.join(dist, 'electron');
}

const env = { ...process.env };
delete env.ELECTRON_RUN_AS_NODE;

const args = [APP_DIR, ...process.argv.slice(2)];
const bin = electronBinary();

console.log('[launch] cwd =', ROOT);
console.log('[launch] app =', APP_DIR);
console.log('[launch] bin =', bin);

const child = spawn(bin, args, { cwd: ROOT, env, stdio: 'inherit' });
child.on('exit', (code, signal) => {
  if (signal) process.kill(process.pid, signal);
  else process.exit(code == null ? 0 : code);
});
