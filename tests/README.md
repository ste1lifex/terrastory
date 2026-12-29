# tests/ —— 泰拉故事自动化测试

一道**打包前闸门**：页面能不能打开、点了会不会报错、后端接口是不是还在。
背景是 v0.1.0 的 `web/gen.js` 里 `box is not defined` —— 只 curl 了 API、
没在浏览器里打开过生成页，整页 `ReferenceError`。这套测试专门堵这类洞。

## 离线回归

`python -m unittest tests.test_setup_offline -v` 在 `tests/_artifacts/` 里的独立测试树使用固定响应，验证目录、单章正文、全库正文、索引构建、续传和演出缺件处理。此测试不访问外网或真实素材库。

`python -m unittest tests.test_reader_offline -v` 使用 Playwright 和本机 Chrome、Edge 或 Chromium 测试首次选章、后台索引、素材修复、跨章连播、续读、收藏和无配音入口。阅读进度用例还覆盖临时回看、在阅读与演出之间切换、滚动到页底，以及未读台词、人物、插画和配乐的隐藏范围。测试加载本地 `web/`，用内存中的章节和模拟音频事件，关闭 GPU 加速，无需启动后端或准备剧情库。缺少浏览器或 Playwright 时会跳过。

用 `python -m unittest tests.test_runtime_install -v` 测试配音组件安装。测试用临时的小分片模拟续传、源不支持续传、校验失败和卸载，并验证模型下载进度，整个过程不使用显卡。


轻量包可用 `python tests/test_pack.py --zip _pack/terrastory-portable-lite-v0.2.1.zip --empty` 验证空库启动。该模式不会挂入本机的剧情素材库。

静态组还包含按章表情下载、缓存跨目录复用、失败重试、旧版数据兼容和轻量包内容检查。可单独执行 `node tests/ui/test-sim-faces.mjs` 检查表情贴图、缺图后重试和快速切换，或执行 `node tests/test_sim_decisions.mjs` 检查跳句、改选和重开。浏览器阅读套件还会验证立绘特写移动时的表情位置。

## 一键跑

```bash
# 首次：装测试工具（eslint 钉在 8.57.1，只给 tests/test_static.py 用）
npm install

# 全跑：起后端（自动选空闲端口）→ A API / B 前端 / C 静态 → 汇总
python tests/run_all.py

# 只跑其中几类
python tests/run_all.py --only api
python tests/run_all.py --only static,api

# 失败 / 想留现场：保留截图 / console 原文 / Chrome 临时目录
python tests/run_all.py --keep

# 复用已经在跑的后端（不自己起）
python tests/run_all.py --base-url http://127.0.0.1:7899

# 打包机没有浏览器时：B 会显示「跳过」，不算失败
```

退出码：`0` 全过（没有浏览器时 B 跳过也算过）；`1` 有失败**或有残留**；`2` 参数错误。

**测试自身零残留**：成功后 `tests/_artifacts/`（截图/日志/server.log）、Chrome 的
临时 `user-data-dir`、后端进程与端口全部清掉；只有失败或 `--keep` 才保留现场。
跑完会打印「残留检查」：`_artifacts` 是否清空、后端 pid/端口是否回收、
`data/`（含 `data/audio`）有没有被测试改动、Chrome 临时目录是否删除。
测试不写仓库根/`data/`，只写 `tests/_artifacts/`（已 gitignore）。

`python tests/run_all.py --help` 看全部参数。

## 三类测试

| 套件 | 文件 | 说明 |
|---|---|---|
| **A. 后端 API** | `test_api.py` | `/api/health`、`/api/boot`、`/api/catalog`、`/api/scene`（正文无富文本标签）、`/api/cast`、`/api/audio/<章>/index.json`（浏览器模式演出用）、搜索、立绘反查（有证据有 sprite / 无证据不猜）、thumb webp、DELETE 音频、路径穿越、404。**章节动态挑**（不硬编码 id），数量阈值按接口实测值做相对判断 |
| **B. 前端页面** | `test_ui.mjs` + `ui/cdp.mjs` | 真 headless Chrome + CDP。5 个页面（`#/`、`#/read/<id>`、`#/play`、`gen.html`、`search.html`）**Runtime 零 console error / 零未捕获异常 / 零 4xx（favicon 与「本章无配音」索引 404 除外）**；目录/正文/演出列表数量与接口一致；`#/play` 真点进 `web/sim/host.html`，断言 `sim-data.json`/剧本/章节 JSON 都 200 且引擎起来；生成页点章节→角色行、控件、hover「重配」、删除本章 confirm 选取消不发请求；搜索页动态关键词 + 拼音建议 |
| **C. 静态检查** | `test_static.py` | `node --check` 全部前端脚本；eslint `no-undef`（本地 `node_modules/.bin/eslint`，见下）；`web/` 不引用已移除路径；HTML 引用的本地 css/js 真实存在 |

### 关于 eslint `no-undef`

静态检查里最值钱的是 `no-undef`（v0.1.0 的 `box` 就是这么抓）。
仓库根 `package.json` 把 `eslint` **钉在 8.57.1**（`--no-eslintrc` 那套参数可用）：

```bash
npm install     # 仓库根，只装测试工具（产品前端没有构建步骤）
python tests/run_all.py --only static    # 4/4，真跑 eslint
```

没有本地安装时才退回 npx：设 `TS_ESLINT_ALLOW_INSTALL=1` 会联网临时装
`eslint@8.57.1`（会在 npm 缓存里留临时安装，不推荐打包机用）。

实测在 `12382cc` 的 `web/gen.js` 上能报 `1199:5 'box' is not defined`，
在修复后的 HEAD 上 0 命中。

## 单独跑某个文件

```bash
python tests/test_api.py                 # 自己起后端
TS_BASE_URL=http://127.0.0.1:7899 python tests/test_api.py
python tests/test_static.py
node tests/test_ui.mjs --base-url http://127.0.0.1:7899
node tests/test_ui.mjs --base-url http://127.0.0.1:7899 --only gen,search
```

`test_ui.mjs` 自动找 Chrome / Chromium / Edge，也可以用 `TS_CHROME` 指定：

```bash
TS_CHROME="C:/Program Files/Google/Chrome/Application/chrome.exe" node tests/test_ui.mjs --base-url ...
```

## 产物测试（测解压后的包，不是源码）

源码绿 ≠ 包绿。今晚两次事故都是「源码对、包不对」：

- v0.1.0 包内缺 `urllib3`（只解压了第一个分片）→ 用户下载第 2 步崩；
- v0.1.1 包内 `app/pipeline/oss/` 是空的（build_pack 白名单只带 `.py`）→
  演出页 `$ is not defined / createjs is not defined`，舞台全黑。

`tests/test_pack.py` 直接对**解压后的包**做四层检查：

1. **静态完整性**：`runtime/python/python.exe` 能跑；包内 Python import
   `requests, urllib3, fastapi, uvicorn, numpy, soundfile, pypinyin, torch, transformers`；
   `app/pipeline/oss/` 的 jquery / preloadjs / krliov.toolbox / arknights-scenario.css
   都在且非空；`app/web/` 关键页面（index/gen/search/setup/broken + sim/host + 引擎脚本）；
   不允许 `app/data/**`、非 `runtime/` 的音视频。
2. **包内后端**：用**包内 Python**、cwd=`app/` 起 uvicorn；`/api/health`、
   `/api/setup/status`、`/api/boot`；`/sim/<oss 文件>` 必须 HTTP 200。
3. **真开页面**：复用 `tests/test_ui.mjs`（真 Chrome + CDP）——5 个页面零 console
   error / 零未捕获异常，`#/play` 点章节进 `sim/host.html`，断言 `sim-data`/剧本/
   章节 JSON 200、`window.system` 与 `#sim_stage` 存在、`#ts_boot` 已移除。
4. **退出即清理**：后端进程/端口、临时解压目录、data 挂载、Chrome 临时目录；
   成功删 `tests/_artifacts/pack/`，失败或 `--keep` 才保留。

```bash
# 直接测一个已解压目录
python tests/test_pack.py --tree _pack\_verify\terrastory-portable-lite

# 自动解压 zip 再测（分片给 part1ofN 即可，自动按 part 顺序逐片解压）
python tests/test_pack.py --zip _pack/terrastory-portable-lite-v0.2.1.zip --work %TEMP%\ts_pack_test

# 只做静态/接口、不跑浏览器
python tests/test_pack.py --tree <dir> --only static,api

# 需要正文与演出时，显式指定独立的测试库
python tests/test_pack.py --tree <dir> --data <独立测试库>
```

没有指定测试库时，新包直接验证欢迎页和下载管理。只传 `--only ui` 也会拉起包内后端。根目录的共享素材不会自动挂载。传 `--data` 时测试程序会临时挂载指定的目录并在结束后卸载，请使用独立副本。

## 打包闸门

`pack/build_pack.py` 默认在构建前后各跑一道闸门，不通过直接 `die`（不出包）：

```bash
python pack/build_pack.py --edition full              # 构建前：静态 + API；构建后：产物测试
python pack/build_pack.py --edition full --full-test  # 构建前连前端页面一起测（要浏览器）
python pack/build_pack.py --edition full --skip-test  # 临时跳过构建前闸门
python pack/build_pack.py --edition full --skip-pack-test  # 临时跳过产物测试
```

产物测试在 zip 写完后执行：`tests/test_pack.py --zip <第一片> --only static,api,ui`。

## 覆盖不到什么（别把「全绿」当无敌）

- **TTS 出声**：`/api/dub` 只验证接口契约/任务状态，不真的合成音频（要 GPU + 权重，几分钟起步）。
- **8 GB 素材下载**：`pipeline/bootstrap.py` 的下载、断点、分片解压不在测试里。
- **Electron 窗口本身**：产物测试只起包内 `runtime/python` + uvicorn，再用 Chrome 开
  `http://127.0.0.1:<port>`；`TerraStory.exe` 的窗口、`tstory://` 协议、preload IPC、
  安装/杀软/低完整性 ACL 这些不测（但包内 Python/依赖/oss/web 静态和演出页已覆盖）。
- **演出引擎**：只验证宿主页能加载到 `sim-data/剧本/oss` 且 `window.system` 起来，
  不做完整剧情播放的像素/时序断言。
- **视觉回归**：没有像素比对，只截图留证。
- **搜索排序质量**：只断言「有结果 / 拼音首条是刻俄柏」，不评估相关度。
- **并发/性能**：没有压测；UI 用例是串行跑的。
