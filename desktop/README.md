# 泰拉故事 · 桌面版（Electron + Web）

一个 app 里同时装 **文本模式** 和 **演出模式**，UI 参照 <https://ak.hypergryph.com/>：
深墨底 `#0d0d0f`、金色点缀 `#c9a227`、超大标题 + 很宽的字距、大量留白、细线分隔。

```
desktop/            Electron 主进程 + 一个零依赖 dev server
  main.js           窗口 / ipc / tstory:// 资源协议 / 截图
  preload.js        contextBridge：只暴露读数据、读进度、拼资源 URL
  dev-server.js     浏览器后备（无 Electron 时全功能）
web/                渲染层（原生 ES5+，无构建步骤）
  index.html
  app.js            路由 + 目录 / 文本 / 演出三块
  style.css         官方风样式
```

## 三种跑法

| 方式 | 命令 | 能力 |
|---|---|---|
| **Electron（推荐）** | `cd desktop && npm install && npm start` | 全部：目录 / 文本 / 演出 / 逐句配音 / 进度 |
| 浏览器（dev server） | `cd desktop && npm run dev` → <http://127.0.0.1:7862/> | 与 Electron 等价（数据走 node 读盘，不依赖 app.py） |
| 浏览器（现有后端） | `python -m uvicorn app:app --port 7861` → 打开首页 | 只有目录 + 文本；`app.py` 没有演出数据接口 |

Electron 用 `file://` 加载 `web/index.html`，数据全走 `preload.js`
暴露的 ipc，**不需要起 Python 后端**。

> 若 `npm start` 提示 `Electron 主进程没有正常初始化`：环境里带了
> `ELECTRON_RUN_AS_NODE=1`。`main.js` 已会自动剥离该变量重新拉起自己；
> 如果还是不行，手动 `unset ELECTRON_RUN_AS_NODE`。

> 若 `npm install` 之后 `node_modules/electron/dist/` 是空的（npm 11 默认不跑
> 依赖的 postinstall），补一句 `node node_modules/electron/install.js`
> 或 `npm approve-scripts electron` 再 `npm rebuild electron`。

### 截图

```bash
cd desktop && npm run shoot     # 写 ../docs/screenshots/*.png 后自动退出
```

`--shoot` 模式通过 `window.__tsShoot()` 在页面里导航到指定视图、`seek` 到指定
演出 cue、等图片加载完 + 打字机走完，再 `webContents.capturePage()`。

## 数据接入

| 数据 | 来源 | 备注 |
|---|---|---|
| 目录 3003 条 | `data/library/catalog.json` | 主进程把 `hasScene / hasMedia / hasAudio` 打上再给渲染层 |
| 章节正文 | `data/library/scene/<id>.json` | 五语 + `spk_*` |
| 演出数据 | `data/library/media/<id>.<hash>.json` | `graph.lines` |
| 立绘定位表 | `data/assets/character.json`（本地）→ CDN 兜底 | 1872 组 `pos/size/array/groups` |
| 逐句配音 | `data/audio/<sceneId>/index.json` + `*.wav` | 按 line id 索引 |
| 演出图片/音乐 | `data/assets/`（`manifest.json` 是权威索引） | 缺了回落 `https://torappu.prts.wiki` |

### 资源解析（`tstory://asset/<rel>`）

渲染层只说"我要 `assets/avg/background/xxx.png`"或"我要这条 music cue 的资源"，
主进程按下面顺序找：

1. **`data/assets/manifest.json`** 的多种别名（大小写不敏感）：
   `background/x.png`、`avg/background/x.png`、`images/x.png`、
   `characters/<group>/<group>$N.png`、`audio/music/<act>/x.mp3`、`audio/avg/x.mp3`；
   以及 manifest 的 `key` 字段（脚本名）。
2. 目录布局兜底：`data/assets/{background,images,characters,audio}/...`，
   并把演出数据里多出来的 `assets/dyn/`、`audio/sound_beta_2/` 前缀剥掉。
3. CDN：`backgrounds/` → `background/`，**文件名再试一次全小写**
   （如 `53_g16_sunnyday_L1` 只有小写版）；`.prefab` 这类 Unity 资源直接跳过。
4. 都没有就 404，渲染层**静默跳过**（act53side 有 5 个上游确实不存在的素材：
   1 张动态 KV `act53side_01`、2 个音效、2 个音乐）。

立绘两套命名都支持：新式 `avg_4237_jcinta_1#2$1` → `<group>/<group>$1.png`
（`#2` 是表情、`$1` 是身体变体，表情图 `<group>/2$1.png` 叠在 `faceRect` 上）；
老式 `avg_npc_006` → `<group>/<group>.png` 平铺。

## 演出模式的实现

舞台固定 1280×720，外层按容器 `transform: scale(min(w/1280, h/720))` 等比缩放，
内部全是 CSS 绝对定位 + 过渡，没有上 pixi。

**立绘摆位（照抄 `_probe/render_to8.py`，PIL 与浏览器两端已对齐）**

```
name = "<group>#<sub>$<var>"
body = characters/<group>/<group>$<var>.png      # 老式则 <group>/<group>.png
face = characters/<group>/<sub>$<var>.png        # 仅 face_overlay 组，按 faceRect 叠
k    = meta.size.x / body.naturalWidth
left = slotX + meta.pos.x − body.width*k/2
top  = meta.size.y + meta.pos.y − body.height*k     # 底边落在 size.y + pos.y
slotX: left/1 = 320，center = 640，right/2 = 960
```

**cue 覆盖**

| cue | 处理 |
|---|---|
| `background` | 双层交叉淡入；`layout.fit=coverall` 走 cover、否则 contain，`x/y/xscale/yscale` 全用；`resource=null` → 淡出到黑 |
| `slot` / `actors` | 立绘进出场（opacity + translateY）；同 body 换表情只淡入脸；`focus`（数字或数组）把非说话人压暗 |
| `image` / `illustration` / `image-effect` | 全屏 CG，cover 交叉淡入 |
| `cg-clear` | CG 淡出 |
| `image-wait` | 自动播模式下停顿 `duration` 秒 |
| `image-tween` | 对当前 CG（无 CG 则背景）做 `translate/scale` 推拉，`duration` 走 CSS transition |
| `image-flash` | 白闪（opacity → 0） |
| `cg-item` / `item` | 按 `x,y,layer` 叠图（超过舞台的等比缩到舞台内） |
| `mosaic` | 横向拼接 tile，按 `layout.x/y` 摆放，宽度/高度用数据里的值 |
| `music` | 有本地镜像才播放（`data/assets/audio/music/...`），循环 + `volume`；没有就静音跳过 |
| `blocker` / `curtain` | 黑场透明度（数据里目前没出现，支持着） |
| `camera-shake` | 外层 `translate` 随机抖动 420ms（数据里目前没有该 cue，支持着） |
| `dialogue` | 底部半透明黑条 + 说话人 + 打字机（24ms/字，可点一下补完） |
| `choice` / `screen` | 选项按钮 / 全屏大字 |

**播放控制**：点击/空格推进、`←` 上一句、`a` 自动、`Esc` 回目录；进度条可拖；
自动播 2.6s 无操作会隐藏上下控件；`?cue=N` 可直接定位；退出时记住 cue 位置。

### 演出界面（对齐游戏 / PRTS StoryPlayer）

- **配色与骨架来自 PRTS 的明日方舟设计系统**：`web/style.css` 顶部内联了从
  `docs/reference/arknights-design-system.css` 摘出的 token（暗色语义块落到 `:root`），
  全站随之切换为 `#0f0f10` 画布 / `#18d1ff` 强调色 / `--ak-radius: 0`（不再用金色 + 圆角）。
- **舞台**：16:9、四周纯黑 `#000`、无边框无圆角无阴影，**画面内没有任何控件**。
- **对话区**（复刻 canvas 版式，1280×720 逻辑坐标）：

  | 项 | 值 | 来源 |
  |---|---|---|
  | 遮罩 | 底部 28%，`rgba(0,0,0,.92) → .75(45%) → transparent` | 实测规格 |
  | 正文区 | `left 16.09% / width 57.42% / top 86.99% / height 12.36%` | `MESSAGE_ANCHOR_X 0.28 × 735`, `735/1280`, `626.5/720`, `89/720` |
  | 人名 | 30px（4 字内）/27/25（8 字以上），白色，`font-weight:500` | `NAME_FONT_MAX 30 / MIN 25` |
  | 正文 | 24px、`line-height 1.4`、`#fff`、`word-wrap 735` | 源码 text style |
  | 字体 | `NotoSansHans-Medium`（`web/fonts/*.woff2`，**只在对话区用**，文本模式仍衬线） | 游戏正文同款 |
  | 布局 | 名字左、正文同行跟（`gap .6em`），换行对齐正文起点；**旁白居中** | 实测 + 参考图 |

  四个位置常量抽成 CSS 变量（`.stage { --dlg-left/--dlg-width/--dlg-top/--dlg-height }`），
  想改成 5% 左边距只改一个数。
- **控件**：全部在舞台下方那条控制条里（复刻 prts `.story-controls`：`border-top: 2px solid`
  强调色 + `--ak-bg-surface-2` 底）：`‹ 目录 / 章节标题 / 上一句 下一句 重播 自动 配音 音效 字幕 文本 /
  说话人·配音状态 / 067/411 + 进度条`。自动播 2.6s 无操作时控制条淡出（画面本身不变）。

### 演出引擎（PRTS ScenarioSimulator，主入口）

「演出」入口现在是 PRTS 的 `Widget:ScenarioSimulator`（DOM + canvas 立绘那套），
我们自己写的 `StagePlayer` 只作为后备（`#/play/<id>` / 抽屉里「备用：经典渲染」）。

**宿主页怎么来的**（`desktop/tools/build_sim_host.py`，产物在 `web/sim/`，已入库）：

```
pipeline/oss/Widget_ScenarioSimulator.raw        原始 widget（骨架 + 内联 JS），只读复用
  ├─ 骨架去掉 6 个 <pre> 的数据、去掉 <script>/远程 CSS → web/sim/host.html
  ├─ 4 段内联脚本 → web/sim/engine-1..4.js（运行时按原顺序注入）
  └─ 数据表（3.6 MB sim-data.json + 章节剧本）改为运行时 fetch，再填进 <pre>
web/sim/sim-voice.js         配音模块（只改了音频根可配置，见文件头注释）
web/sim/sim-ui.js            播放控制条（源文件 desktop/tools/sim-ui.js，构建时复制）
```

### 播放控制条（进度 / 回退 / 倍速 / 快进 / 暂停）

`host.html` 底部一条 68px 控制条，**在引擎 960×540 画面之外**（`#ts_viewport` 的兄弟节点，
不参与 zoom、不盖画面）。行为全在 `desktop/tools/sim-ui.js`，**不改引擎源码**：

| 控件 | 实现 |
|---|---|
| 进度条 | `system.txt.index / txt.max`，拖动时预览目标行文本，松手才跳 |
| 回退 / 前进 | 见下面「跳转」 |
| 倍速 0.5/1/1.5/2/3x | 包 `timer.create`，只缩放 `dynamic`（打字机）/ `txt`（推进等待）两个计时器；`fun_delay` 的命令停顿也按倍速缩放；配音 `audio.playbackRate`（`preservesPitch` 保持）由 `sim-voice.setRate()` 跟着改 |
| 快进 | 按住 = 引擎自己的 skip 态（`fun_skip_start`，把 150 帧蓄力顶到差一帧），松手 `fun_skip_stop` + 清掉待触发的 `fun_delay` 回调；期间关配音、计时器压到 1ms |
| 暂停 / 继续 | 清掉引擎 `dynamic`/`txt` 计时器并暂停配音，记下剩余量；继续时按剩余时间重排（打字机从中断处接着打） |
| 快捷键 | `←/→` 前后一句、`空格` 暂停、`[`/`]` 调速、`Esc` 停快进 |

**跳转（回退/前进）怎么重建画面**：`system.txt.index` 挪到目标行 → **用引擎自己的 skip 态
以 1ms/行的速度重放**，沿途命令自己把背景/立绘/音乐重做一遍（不手写画面快照）：

- 回退：`fun_setting('reset')` 清画面 + index=0，再从 0 重放到目标
- 前进：保留已累积的画面，从当前 index 重放到目标
- 落点 = 目标行之后（含）的第一句台词；重放中 `timer_dialog` 被改写成「一帧满字」
- 重放期间 `$.prototype.fadeToExit` 改成**同步删除**：引擎里有「先 `[charslot]` 清场、
  几毫秒后又在同一个 slot 重建」的写法，异步淡出会把新立绘画布塞进一个马上被删的旧容器
- 落地后 `settleVisuals()` 把残留的淡入/淡出一次性收尾，再调 `__SIM_VOICE__.seek(行号)`
  让配音按落点那句重播（`lastI` 游标也一起挪）
- 自动模式开着时跳转，落地后自动恢复（等这句配音播完再推）

**验收**（`--simui`，一个相位一个干净页面，截图 + 画面指纹 + 像素对比写 `logs/simui-*.json`）：

```bash
npx electron . --simui                 # ref/seek/rate/typing/ff/keys/autoseek/bar 全跑
npx electron . --simui --plan=seek     # 只验「回退画面重建」
npx electron . --autova --max=10 --rate=2   # 自动模式 2x：仍要等配音播完
```

`--simui` 的 `seek` 相位里除了「两次重放彼此一致」，还会用**直接扫 `data.txt` 命令**
推算出的「这一刻应该有谁 / 什么背景」做独立比对（`expect`），避免两边错得一样。

和参考实现（`pipeline/make_sim_host.py`）相比只差这一点：数据不内联、脚本外链后注入。

**运行时链路**（`tstory://` 协议，`desktop/main.js`）：

| 请求 | 映射 |
|---|---|
| `tstory://web/sim/host.html` | `web/sim/` → 找不到再回落 `pipeline/oss/`（css/jquery/preloadjs/ui/fonts 不重复入库） |
| `tstory://local/...` | `data/`（`sim/sim-data.json`、`library/scene/<id>.json`、`story/<asset>.txt`） |
| `tstory://asset/assets/...` | `data/assets/`（引擎的 `system.assetUrl` 指这里） |
| `tstory://audio/<scene>/<file>` | `data/audio/`（逐句配音 wav） |

`sim-data.json` 的 `back/char` 里是 `/assets/...` 与 `media.prts.wiki` 的 URL，页面启动时：
- `/assets/...` → `tstory://asset/assets/...`
- `media.prts.wiki` 的立绘 → 查 `web/sim/char-local.json`（构建时用 manifest 生成，39 条）换成本地，
  查不到才留远程 → **断网全绿**

**三个必须踩住的坑**（都在 `build_sim_host.py` 里注释了）：

1. 引擎逻辑画布固定 **960×540**，只能外层 `zoom` 等比放大（`transform: scale` 在这台机器上只缩纵向）
2. 必须补 **`window.RLQ`**（push 形式）和 **`window.mw`**（config.get / user.isAnon）垫片，
   否则第二次 `[Background]` 会因为 `fadeToExit` 未定义卡死
3. `system.assetUrl` 要在赋值瞬间用 **setter 劫持**改掉（音频 URL 在数据阶段就拼好了）

另外两个只有「运行时装配」才会踩的坑：

- 引擎脚本必须**同一轮同步执行**（用内联 `<script>` 注入而不是 eval/外链），
  否则顶级 `let/const` 各成域、`$(document).ready` 的微任务会早于 `system` 定义
- 引擎的 `system.preload.init()` 挂在 **`window.onload`** 上；页面 load 完后才注入脚本时
  要手动补一次 `window.onload()`，否则预载永远不结束

**自测**（`npm run simtest` / `npm run simtest:offline`，同进程内拦外网）：

```bash
npm run simtest           # 目录 → 演出入口 → 自动跑 10 句，截图 + 命中率
npm run simtest:offline   # 同上，但把所有非 file/tstory/localhost 请求 cancel 掉
```

结果：online / offline 各 **10/10 命中**（prefix 4 / exact 5 / prefix+name 1），
两张截图分别是「舞台 + 立绘 + 对话框 + 配音 HUD」。

**立绘落地验收**（`--stageprobe`，逐张 canvas 判「画出像素 / 跨域污染 / 空白」）：

```bash
npx electron . --stageprobe --scene=<sceneId> --tag=<名字> --offline
npx electron . --stageprobe --scene=<sceneId> --tag=<名字> --cue=98   # 老章节直接重放到第 N 行
npx electron . --stageprobe --page=play --tag=playlist                # 只截导航「演出」列表页
```

判定口径：`local-pixels` = 本地图且 alpha>0 像素 > 0；`remote-drawn` = 线上图
（画进 canvas 后跨域污染，getImageData 抛 SecurityError，能抛就说明图画上去了）；
`BLANK` = 画布干净且全透明（立绘没加载）。同时用 `session.webRequest` 记录
`characters/*` 的请求 URL 与状态码，`logs/stageprobe-<tag>.json` 里留完整报告。
`--simlog` 可把渲染进程 console 转发到主进程日志（找 `Linked key [...] not exist` 用）。

### 逐句配音（演出模式）

- `data/audio/<sceneId>/index.json` 的 `items[].key` 就是台词的 line id，
  命中就播 `data/audio/<sceneId>/<file>`（Electron 走 `tstory://audio/...`，
  浏览器走 `/api/audio/...`），没命中**静默跳过**（多数章节还没配音）。
- **三个 `<audio>` 元素互相独立**：`this.voiceEl`（台词）、`this.musicEl`（BGM）、
  `S.audio`（文本模式逐句播放）。切句时只 `pause()` + `currentTime = 0` 台词元素，
  不会误伤 BGM。
- 两句之间留 **150–250 ms** 间隙（`playVoice` 里按上一句结束时间算，实测端到端 ~170–250ms），不硬切。
- 自动播模式下：台词播完才推进（`handleVoiceEnd` → `scheduleAuto`），
  没配音的句子按字长读秒；手动点击可以跳过（会先停掉当前配音）。
- 舞台右上「配音」开关（默认开），关掉就是纯演出；底部状态栏中间显示
  「● 说话人 · 配音 5.2s / 无配音 / 配音已关闭」，金点亮＝正在播。
- 数据异常有兜底：`error` 事件、`play()` 拒绝、以及 `dur + 2.5s` 的看门狗，
  任一触发都按"这句播完"处理，不会把连播卡死。

实测（本机 Electron，08_end / 411 cue / 209 句配音 / 1012.9s）：

| 跑法 | 结果 |
|---|---|
| 从头 961s | 走到 cue 377，配音 79 句全部 `ended`，0 报错；平均 0.39 cue/s |
| cue 370 起 150s | cue 370 → 402，28 句配音 |
| cue 398 起 28s | cue 398 → **411（finished）** |
| 配音间隔实测 | 221 / 229 / 229 / 229 / 231 ms |

长句（9.9s 配音）期间 cue index 本来就不动，属于"等配音播完"，不是卡住；
整段采样里 voice 状态 playing 349 / pending 17 / idle 17（idle = 该句没有音频）。

### 音效（演出模式）

数据：`data/library/sfx/<sceneId>.json`（1201 章已生成）。`at` 是演出数据
`graph.lines` 的**数组下标**，推进到该行时触发；`path` 相对 `data/assets/`，
实际文件是 `<path>.mp3`（Electron 走 `tstory://asset/...`，浏览器走 `/asset/...`）。

- **每个 channel 一个独立 `<audio>`**（`SfxPlayer.pool`），和 `voiceEl` / `musicEl`
  完全隔离：台词、BGM、音效三层可以同时出声。
- 同 channel 后一条覆盖前一条；`stop:true` 按 `fadetime` 淡出后 `pause + currentTime=0`。
- `path=null`（上游确实没有这个音效）**静默跳过**，只记一条 `missing`。
- `loop:true` 循环到 stop / 换章；跳转（seek）和离场都会 `stopAll()`。
- **同一个 `at` 上"play 紧跟 stop"**（剧本语义是"这一行之后停"）会把 stop 延后到
  下一次推进执行，避免刚起播就被掐掉。08_end 的 `d_avg_warning` 就是这个情形：
  实测播放了 4.0s 后按 0.2s 淡出。
- 剧本里 `playsound(volume=0)` + `SoundVolume` 渐入很常见，而 `SoundVolume` 没进
  sfx 数据，所以 `volume<=0` 按 0.7（×0.9 主增益）播，否则 bgs 环境音会整条静音。
- 舞台右上「音效」开关（默认开），底部状态栏右侧实时显示活动音效通道数。

实测（Electron，08_end）：

| 指标 | 结果 |
|---|---|
| 150s 连播 | cue 79，台词配音 30 句，**音效 play 7 / stop 2 / missing 0** |
| `d_avg_driveincar`（loop, bgs, at=7） | 起播→在 at=66 收到 `stop bgs fadetime=2`，2s 淡出后归零 |
| `d_avg_warning`（loop, b, at=76） | 起播后延后一条推进（≈4.0s）再按 0.2s 淡出 |
| 三层共存 | 40s 采样：`voice:true / music:true(m_avg_relax_loop.mp3, vol 0.3) / sfxChannels:["bgs"]` 同时为真 |


**自测**：```bash
npm run autotest                      # 08_end 从头自动连播 900s，结果写 logs/autotest-voice.json
# 或浏览器里打开：
# http://127.0.0.1:7862/#/play/<id>?cue=0&autotest=150   → 控制台打印 [autotest] sample / DONE
```

## 文本模式的实现

- 左侧章节树（分类折叠 + 检索 + 当前章高亮），右侧正文；`#/read/<id>?dual=en&line=N` 可深链。
- 五语：主语言 + 对照语言双栏（对照语言该章没译文时自动单栏并提示）。
- 逐句配音：点击任意句 → 定位 + 播 `data/audio/<scene>/<lineId>.wav`；
  底部播放条有 上一句/播放/下一句/语速/连播（A）/从头播放；空格、`←/→`、`a` 快捷键。
- 进度：`app.getPath('userData')/progress.json`（Electron）或 localStorage（浏览器），
  记录每章读到第几句 / 演出停在第几个 cue。

## 已知没做的

- 选项分支：`choice` 只渲染选项，不按 `graph.nodes` 走真实分支（不做跳转）。
- `bgeffect` / `effect` / `avgdisplay`（动态 KV）在演出数据里没有对应 cue，
  即使出现也没有粒子/着色器；`act53side_01` 这类动态 KV 上游只有 `.prefab`，直接跳过。
- 音效（`playSound`）：演出数据里没有 sound cue，音效路径索引
  （`data/assets/_index/cdn_index.json`）备着但没接。
- 配音生成（原 web/ 的「生成配音」按钮）没移植：桌面版只读已生成的音频，
  生成仍用 `app.py` 的 `/api/dub`。
- 打包（electron-builder）没做，`npm start` 直接跑源码。
