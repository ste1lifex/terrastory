# AGENTS.md —— 项目约定

> 给接手这个仓库的 agent / 人看。当前进度见 README「现状」表。

## 环境

需要 **Python 3.12**（依赖见 `requirements.txt` 与 `desktop/package.json`）、**Node 20+**、可选 NVIDIA 显卡（配音用）。

```bash
pip install -r requirements.txt
cd desktop && npm install
cd .. && npm install   # 仅测试工具（eslint 8.57.1，给 tests/ 的 no-undef 闸门；产品前端无构建步骤）
```

团队内部有一份配好 torch/CUDA 的现成环境；对贡献者来说**任何满足上述版本的 Python 都可以**。
路径相关的真相只有一处：`terrastory/config.py`。

### 三个必踩的坑

1. **不要在只读目录里跑**：首次启动要建索引、写缓存，放在 `C:\Program Files`
   这类位置会因为写盘失败报 `PermissionError 13`。解压/克隆到可写目录。
2. **`HF_MODULES_CACHE` 必须是 Windows 路径**（`<项目根>/_cache/hf_modules`）。
   写 MSYS 的 `/f/...` 时 Windows Python 会去建 `\\f` 目录然后崩。
3. **后台任务的输出不要管道给 `tail`**。`tail` 会缓冲到进程结束，看起来像"卡住了"。
   直接 `> logs/xxx.log 2>&1`，然后读日志文件。

## 启动方式（重要，别踩坑）

```bash
cd <项目根>\desktop && npm start
```

`start` 走 `desktop/launch.js`（跨平台）：cwd 设为仓库根、app 路径传绝对路径、剥离
`ELECTRON_RUN_AS_NODE`。**所有 npm 脚本（start/shoot/autotest/simtest）都经过它**，别再直接写
`electron .`，否则在本机会命中下面这个崩溃。
**不要**直接用 `cd desktop && electron .`——在本机出过 `STATUS_BREAKPOINT(0x80000003)`
硬崩（`app.whenReady()` 之前，无任何输出）。

**根因已定位：工作区的 ACL 完整性级别太低。** agent/DSH 沙箱会往工作区根目录写
AppContainer SID 和 `Low Mandatory Level` 标签，子目录全部继承，于是这棵树里新建的
文件都是 **Low 完整性**：

```
F:\terrastory
  Everyone:(DENY) DeleteSubdirectoriesAndFiles
  S-1-4-...-37495894:(W,D,DC)              ← AppContainer 包 SID
  Mandatory Label\Low Mandatory Level:(NW)  ← 低完整性
```

Chromium 的 sandbox 拒绝加载低完整性文件 → `0x80000003`。同一个病根还会让
**PyInstaller onefile 解不出临时目录**（表现为 `Could not create temporary directory!`）。

修法（构建产物的目录树在打包末尾做一遍，普通机器上是 no-op）：

```powershell
icacls <树> /grant:r "$env:USERNAME:F" SYSTEM:F Administrators:F Authenticated:M Users:RX /T
icacls <树> /setintegritylevel (OI)(CI)Medium /T
```

注意**不要**用 `/inheritance:r`——那会把子对象的 DACL 清空，导致谁都读不了。
`launch.js` 现在仍然保留（跨平台、清 `ELECTRON_RUN_AS_NODE`），保留是对的。

环境里若带 `ELECTRON_RUN_AS_NODE=1`，`main.js` 会自动剥离并重启自己（子进程输出写
`logs/electron-child.log`，不再继承控制台句柄，否则父进程退出时子进程会硬崩）。

**不需要手动起后端，也不需要手动建索引**：Electron 自己探空闲端口拉起 uvicorn、
等 `/api/health` 就绪；搜索索引缺失/过期时在后台自动重建（页面显示进度条）。
后端起不来时界面给「点此重试」，不会让你去命令行。

## 代码边界

- `terrastory/config.py` 是唯一的路径真相，别再到处写死 `<项目根>`。
- `gen_chapter.py` 跑在 GLM 环境；`app.py` / `pipeline/` 也在同一环境（够用）。
- 前端没有构建步骤，`web/` 直接由 FastAPI 的 StaticFiles 托管。
- **`data/` 全部是生成物**，不进 git。删了可以重跑 `pipeline/` 重建。

## 配音链路

```
app.py  /api/dub/{id}
   └─ subprocess: python -m terrastory.gen_chapter --scene-id <id>
         ├─ library.build_cast()         台词 → 逐句清单（含音色）
         ├─ VoiceBank                    参考音频预编码，同音色只算一次
         └─ data/audio/<sceneId>/<key>.wav + index.json
```

- 单块生成（`split_by_len` 打平成一句一次），prompt 永远是真实参考音频 —— 这样没有
  分块自提示导致的接缝/漂移问题。
- 可断点续跑：已有 wav 且 index 里有记录的句子会跳过。
- **不要重新引入 LoRA**：实测它会漏读（12 段漏 1–2 段），得不偿失。

## 文本正则化

`terrastory/tn.py::normalize()` 在合成前调用（`gen_chapter.py`），负责数字/日期/时刻/百分比。
改它必须跑 `python -m terrastory.tn`，19 条用例 + 幂等检查全绿才算过。

铁律：**编号类不要转**（`12F`、`Mon3tr`、`ELC-001`）。`_protect_codes()` 用私有区字符
把编号挖走，转完再贴回；别用带数字的占位符（会被数字规则吃掉）。

## 音色分配规则（`library.voice_for`）

1. `speakerArt` 以 `char_` 开头且有对应 `data/voices/<charId>.wav` → 用干员本人
2. 剧本给了名字且 `name_map` 能反查到干员 → 用该干员
3. 否则（NPC）→ **按性别线索分池**，池里只有两个音色：
   - 男性线索 → `end_admin_m`（终末地男管理员）
   - 女性线索 / 无线索 → `end_admin_f`（女管理员，无线索时默认女）
4. 旁白 → `_npc`（佩丽卡）

终末地只保留这三个音色（佩丽卡 + 男女管理员）。**不要**再引入别的终末地角色——
用户试听认为多个音色「喧宾夺主」，抢了干员的戏。

### name_map 的三条排除规则（`pipeline/build_name_map.py`）

映射表靠「`speakerArt` 投票」生成，而 `speakerArt` 记的是**那一帧屏幕上的立绘**，
不是说话人，所以必须挡住这三类，否则会污染下拉框：

| 规则 | 例子 | 原因 |
|---|---|---|
| `GENERIC` 泛称 | 村民、士兵、旁白、？？？ | 不是具体人物 |
| `OBJECT` 物件/媒介 | 收音机、广播、屏幕、电话里 | 实测「收音机」被投成缄默德克萨斯 |
| `COMPOSITE` 多人合说 | 陈&梁洵&左乐、雷蛇&芙兰卡 | 一票投给其中一人，不能当他的常用名 |

展示层还有一道 `_is_person_name()` 过滤，优先取像人名的称呼，没有就退回角色表正式名
（避免下拉框出现「冷静的猎人」「缪尔赛思的声音」）。

## 验收口径

改完代码至少要跑：

```bash
# 全套自动化测试（起后端 → API / 前端页面 / 静态检查；退出码非 0 = 有失败或残留）
# 首次先 `npm install`（仓库根）：test_static.py 的 eslint no-undef 用本地 8.57.1
python tests/run_all.py

# 只改后端/前端时也可以只跑其中一类
python tests/run_all.py --only api
python tests/run_all.py --only ui          # 需要 Chrome/Edge
python tests/run_all.py --only static      # 需要仓库根 npm install 装好 eslint

# 成功后自动清 tests/_artifacts、Chrome 临时目录、后端进程；--keep 才留现场

# 产物测试（打出来的 zip / 解压目录；pack/build_pack.py 打完包会自动跑）
python tests/test_pack.py --tree <解压目录>
python tests/test_pack.py --zip _pack/xxx.part1of2.zip --work %TEMP%\ts_pack_test

# 语法
python -c "import ast;ast.parse(open('app.py',encoding='utf-8').read())"

# 接口
curl -s http://127.0.0.1:7861/api/health   # 7861 是浏览器调试模式的固定端口；桌面版由主进程自选端口
curl -s "http://127.0.0.1:7861/api/scene/ak_obt_guide_beg_0_welcome_to_guide" | head -c 300

# 一段配音（限 5 句，约 70 秒）
curl -s -X POST "http://127.0.0.1:7861/api/dub/<sceneId>?limit=5"
```

> **页面类改动必须过 `tests/run_all.py --only ui`**（真浏览器打开 5 个页面）。
> v0.1.0 的 `box is not defined` 就是只 curl 了 API、没开页面漏掉的。
> `pack/build_pack.py` 已把 `static,api` 卡在打包前；`--full-test` 连前端一起卡。
> **打包后还要过产物测试**（`tests/test_pack.py`）：源码里有、包里缺的
> `urllib3` / `pipeline/oss` 只有解压 zip 真跑才会暴露；`--skip-pack-test` 临时绕过。

## Git

- `.gitignore` 已排除 `data/`、`_cache/`、`_probe/`、`logs/`、`_pack/`、`docs/_shots/`、`_github/`
- **公共仓（GitHub）是主仓的干净快照，用脚本同步，别手工拷**：

  ```bash
  python pipeline/sync_public.py --dry-run          # 先看会改什么
  python pipeline/sync_public.py --push --message "同步到 v0.1.5"
  ```

  它在 `_github/`（独立 git 仓库，单次提交、无历史）里工作：逐文件 `git show HEAD:<path>`
  取原始字节写入，**回读校验哈希**——别再用 `git archive`，主仓没有 `.gitattributes`，
  导出时 `.raw`/`.svg` 这类会被行尾转换悄悄破坏（踩过一次）。
- 推代码：`cd _github && git push`（凭据走 Windows 凭据管理器）
- **素材与产物一律不进仓库**：`data/` 是生成物，`_pack/` 是打包输出
- 提交前可自查：`git ls-files` 里不该出现 `data/`、`_probe/`、`logs/`、`_pack/`
- 依赖：`requirements.txt`；桌面端：`desktop/package.json`

## 踩过的坑（别再踩第二次）

### `speakerArt` 只代表「屏幕上那一帧的立绘」，不是说话人

剧本里「收音机」在说话，`speakerArt` 记的却是当时屏幕上的德克萨斯 →
按立绘投票会把「收音机」记成缄默德克萨斯。同理「？？？」这一章是格拉尼、
下一章是斯卡蒂。**结论：任何靠立绘反推身份的映射，作用域必须是「章节」，
不是全局名字。** 立绘查不到就**不猜**——错的立绘比没有更误导。

`pipeline/build_name_map.py` 靠这条规则生成，必须挡住三类名字，否则污染下拉框：

| 规则 | 例子 | 为什么 |
|---|---|---|
| `GENERIC` 泛称 | 村民、士兵、旁白、？？？ | 不是具体人物 |
| `OBJECT` 物件 | 收音机、广播、屏幕、电话里 | 不是人 |
| `COMPOSITE` 合说 | 陈&梁洵&左乐 | 一票投给其中一人，不能当他的常用名 |

展⽰层还有 `_is_person_name()`（2–4 字中文 / 英文代号、不含标点）+ 票数门槛
`MIN_LABEL_VOTES=8`，挡住「维多利亚游客？」这类临时称呼。

### 音色解析：按「编号 + slug」，不要只认数字

`char_<编号>_<slug>` 里 **slug 是身份**，编号只是线索，两者都可能不规整：

```python
# 解析顺序（library._voice_candidates）
1. 原样 char_341_amona_2
2. 别名表 data/voices/aliases.json        char_007_closre → char_4228_closur（可露希尔换过编号）
3. 剥尾部 _数字                            char_002_amiya_1 → char_002_amiya
4. 编号回退（**仅当该编号在角色表里唯一**）  char_341_amona_2 → char_341_sntlla（寒檀，本名西蒙娜）
5. 合说拆分                              安洁莉娜&塔妮 → 安洁莉娜
```

**禁止**不加「唯一性」判断就拿编号去匹配——`char_007_closre`（可露希尔旧 id）
和 `char_4228_closur` 是同一个人但编号不同；反过来同一编号也可能撞。

> `char_259_Jessica_1`（剧情杰西卡）用原版 `char_235_jesica`，不是涤火异格。

### 富文本标签有三条数据链路

剧本里有 928 处 `<color=#000000>`、若干 `<p=1>…</>`。**只修后端没用**：

```
uvicorn      GET /api/scene         → library.playback_lines()   ✅ 后端清
Electron     ts:scene IPC → main.js → lines: scene.lines          ❌ 原样
npm run dev  dev-server.js          → lines: scene.lines          ❌ 原样
```

所以 `web/app.js` 的 `pickText()` / `pickSpk()` 必须自己再清一遍（白名单标签，
`<p=N>` 换行而不是删掉，否则分段会粘成一句）；后端 `strip_rich()` 作为兜底。

### 长任务一律走 schtasks + bat

**不要**让 agent 在「无人值守」时自己决定用 nohup / 后台 job 脱离会话——
新会话的沙箱会弹权限审批，没人点就永久挂住（实测挂了一整夜，什么都没跑）。

```bash
# 正确做法：在能跑的时候就落成计划任务
schtasks /create /tn ts_xxx /tr "<项目根>\logs\run_xxx.bat" /sc once /st 23:58 /f
schtasks /run /tn ts_xxx
```

### 端口复用会在修复后继续跑旧代码

Electron 探到已有服务就不新起 uvicorn。改完后端代码后**必须确认**
`55870` 之类端口上没有残留进程，否则你以为在测新代码。

### 演出剧本（`data/story`）是独立的一步，漏了就会 `text 404`

`web/sim/host.html` 的演出引擎读的是 **ScenarioSimulator 原始 DSL**
（`data/story/<asset>.txt`，asset 来自 `data/library/scene/*.json` 的
`lines[].source.asset`）。它和章节正文 / 演出数据（`library/scene`、
`library/media`）是三套数据。v0.1.4 的发布链路只下了后两套，于是便携包
「正文能读、一点演出就 404」。

- 下载脚本：`pipeline/fetch_story_text.py`（只下本地章节引用的约 2000 份，
  源是 ArknightsGamedata，带两个 GitHub 镜像兜底）
- bootstrap 步骤名：`story`，在 `library` 之后、`assets` 之前；
  `terrastory/setup.py` 的 assets 任务必须把 `story` 带上
- `pack/build_pack.py` 的 `PIPELINE_FILES` / `REQUIRED` 都要有它
- `terrastory/setup.py::assets_ready()` 按章节数的 90% 卡下限（上游确实
  有 6 份剧本不存在）

### 体积口径不要包含 `data/voices/.cache`

`data/voices` 全量参考音色只有 **约 110 MB**（400 多个 24kHz 单声道 wav）。
开发机上 `.cache/asr/faster-whisper-large-v3/model.bin` 有 2.9 GB，把它算进
「用户要下的参考音色」会让 `EST_ASSETS` 虚高到 11 GB：真实素材下完了，进度
也只到 70%，而且 bootstrap 会误报「voices 明显小于预期」。
`setup.assets_bytes()` 用 `skip_top=(".cache",)`、bootstrap 的 `dir_stat()`
对 voices 步骤同样跳过 `.cache`。真实全量约 **7.8 GB**。

### 官方角色表文件名：下载的是 `character_table_cn.json`

`pipeline/build_name_map.py` 首启下载并缓存的是
`data/library/character_table_cn.json`（旧开发机手工放的是
`character_table.json`）。`library.char_names()`、`build_pinyin_index.py`
都要**先认 `_cn`**。只认旧名字的后果（v0.1.4 实测）：

* 配音页音色名退回剧本临时称呼（诗怀雅 → 富家女）
* `_voice_candidates` 的编号回退全废，煌（`char_017_homura_3`）掉进 NPC 池

另外 `library.name_to_char()` 用官方名在运行期兜底：即使 `name_map.json`
是旧版 / 建表时 GitHub 不通，名字对得上也能拿到本人音色。

### 旁白 / NPC 参考音色走公共仓 seed 下载

`_npc`（佩丽卡）和 `end_admin_f/m`（终末地管理员）不是干员语音，`fetch_voices.py`
不产它们；开发脚本 `fetch_endfield_voices.py` 从 B 站语音集切（要 yt-dlp + ffmpeg
+ whisper，不能进发布链路）。成品（3×wav+txt，约 550 KB）放在
`pipeline/seed/voice_refs/`（带 `provenance.json` 记录 BV/起始秒/文本），首启由
`pipeline/fetch_reserved_voices.py` 下载到 `data/voices/`：

* bootstrap 的 `voices` 步骤 = `fetch_voices.py` + `fetch_reserved_voices.py`
* 下载源是**公共仓** raw + 两个镜像（`ghfast.top` / `gh-proxy.com`）；
  改完这些 seed 文件要 `python pipeline/sync_public.py --push` 推公共仓，
  否则新装用户下载 404
* 打包**不带**这个目录（`pipeline/seed` 不在 `PIPELINE_FILES`），包里也没有音频
* `setup.assets_ready()` 要求这三个 wav+txt 存在；`library.npc_fallback_voice()`
  只是最后兜底（缺了会用稳定挑出的干员音色，并在后端日志告警）

### 便携包默认单个 zip（只发网盘）

`pack/build_pack.py --split-cap-gb` 默认 **0 = 不切分**：整包一个 zip，直接传网盘。
只有要发 GitHub Release（单文件 2 GiB 上限）时才传 `--split-cap-gb 1.90`，
此时最后一片带 `PART2.ok`、README/启动器会改成「所有分片解压到同一目录」的说明。

### 用户内容/中间物不要进体积口径，也不要进包

打包审计会删 `app/data`、`data/`、`logs/` 和所有音频；可参考
`pack/build_pack.py::purge_user_content()`。素材一律由首启下载产生。
