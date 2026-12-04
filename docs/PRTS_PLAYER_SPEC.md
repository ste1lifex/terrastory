# PRTS 演出播放器 · 播放逻辑规范

> **来源与许可**：本文档是对 PRTS.wiki 前端演出播放器行为的**反编译 / 逆向**记录，
> 由本项目自行整理撰写，不是对方源码的复制。
> 参考对象：
> - `Widget:ScenarioSimulator`（旧版 DOM 播放器，wiki 源码未混淆）——CC BY-NC-SA 4.0
> - `StoryPlayer`（新版 pixi/canvas 播放器，rolldown 打包压缩，`StoryPlayer.DdUuBxIH.js`
>   + `context.gq-G4CUt.js`）——CC BY-NC-SA 4.0
>
> 文中仅出现 < 3 行的短片段作为证据。本项目产物（本文档 + `pipeline/prts_script.py`）
> 是独立实现，**不得直接搬运对方代码段**。
>
> 标记约定：**【Sim】** = 旧 DOM 播放器证据；**【SP】** = 新版 StoryPlayer 证据；
> **【数据】** = 对 `data/story` 全站 5777 个剧本的实测统计；
> **【未定】** = 没有逆出结论，不要当成事实使用。

---

## 0. 一句话总览

官方剧本 `.txt` 是**逐行命令流**：`[命令(参数)]行尾文本`。整篇先按行切分（支持 `\`
续行、`//` 注释、空行跳过），每行用同一个正则分出「命令名 / 参数串 / 行尾文本」三段；
参数串再按顶层逗号切成 `k=v`。命令名大小写不敏感，未知命令**静默忽略**。
演出状态（立绘槽位、focus 压暗、CG 层、遮罩层）是**跨命令保持**的，
清除靠专门的命令（`[charslot]` / `[hidecgitem]` / `[Dialog]` / `[Image]` …），
不是靠新命令自动覆盖。这一条是本项目此前语义 bug 的总根源。

---

## 1. 分词与解析

### 1.1 行切分（【SP】`context.gq-G4CUt.js` 的 `z()` / `B()`）

1. `\r\n`、`\r` 统一成 `\n`，按 `\n` 切行。
2. **续行**：若某行以反斜杠 `\` 结尾，去掉 `\` 后**直接拼接**下一行（不插空格；
   下一行的行号不保留，续行归到第一行的行号）。【数据】全站 2093 行发生续行。
3. **丢弃**：空行、纯空白行、`//` 开头的注释行（`/^\s*\/\//`）。【数据】注释行 7 行。
4. 行号按**物理行** 1-based 记录（续行用首行行号）。
5. 全篇解析完后，若最后一行不是 `[endtip]`，**自动补一条** `[endtip(block=true)]`
   （【SP】`B()`；【Sim】旧版没有这个补尾，靠 `txt_next()` 的 index>=max 收尾）。

### 1.2 单行正则（两个实现完全一致）

```js
^\[\s*(?:(.*?)\((.*)\)|(?:([.|\w]*)|(.*)))\s*\]\s*(.*)
```

| 组 | 含义 | 例 |
|---|---|---|
| 1 | 带括号的命令名 | `Background(image="x")` → `Background` |
| 2 | 括号内参数串 | `image="x"` |
| 3 | 裸命令名（无括号，字符集 `[.\|\w]`，**允许点**，所以 `battle.pause` 是合法命令名） | `[Dialog]` |
| 4 | 无括号时的「其它内容」，用于 `name="X"` 台词头 | `name="阿梅利亚"` |
| 5 | `]` 之后的行尾文本（台词 / 命令的 content） | `“小飞虫”全被它们打掉了……` |

正则**不匹配**（整行没有 `[...]` 头）→ 该行是 **narration**（旁白，整行都是文本）。

### 1.3 三种行的判定顺序（【SP】`R()`）

1. 若组 4 整体匹配 `^name\s*=\s*"((?:\\.|[^"])*)"$` → **台词行**：
   `{kind:'dialogue', speaker:<解转义后的名字>, text:<组5>}`。
   - 只认 `name` 一个键；`[name="X" color=#fff]` 这种**不会**被当成台词头（会走下面的命令分支）。
2. 否则 → **命令行**：`command = (组3 || 组1 || 'dialog').trim().toLowerCase()`。
   - 组 3/1 都没有时（即方括号里只有 `k=v`）命令名**回落为 `dialog`**，
     于是 `[name=阿梅利亚]台词`（不带引号）仍然是一句台词：命令 `dialog` + 参数 `{name:'阿梅利亚'}` + content=台词。
   - `paramPresent = 组2 !== undefined || !!组4`。
3【数据】各形态行数：带括号命令 601,661；纯 `name="X"` 台词头 376,611；
   裸命令 122,377；无 `[...]` 的旁白 49,960；`[k=v]` 形式 1,247（其中 `[name=…]` 1,204）。

### 1.4 参数串 → 字典（【SP】`I()` / `de()` / `F()` / `P()`）

1. **顶层逗号**切分：引号内的逗号、`()` 内的逗号不切。
   `posfrom="400,350",posto="100,100"` → 2 个参数。
2. 每段在**第一个** `=` 处切：`key = 左.trim()`，`value = 右.trim()`
   （去除空格 / `\u0085` / `\0`）。**没有 `=` 的裸 token 直接丢弃**
   （【Sim】旧实现会把它当 key 存成 `undefined`；【SP】新版丢弃）。
3. 段尾是逗号且 value 为空 → `None`（`k=,` 不等于 `k=""`）。
4. key **不做小写化**（【SP】新版大小写敏感；【Sim】旧版 `toObject()` 会 `toLowerCase()`）。
   → 兼容做法：查参数时先精确匹配、再忽略大小写兜底。
   【数据】剧本里 `xScale` / `xscale`、`fadetime` / `fedetime` / `fadetiem` 都出现过。
5. **value 类型推断**（`F()`）：
   - `"..."` / `'...'` → 字符串，并按 JS 规则解转义（`\uXXXX`、`\n`、`\r`、`\t`、`\b`、`\f`、`\/`、`\\`、`\'`、`\"`）
   - `true` / `false` → 布尔
   - `null` / `undefined` → 空
   - `NaN` / `Infinity` / `-Infinity` → 数值
   - `0x…` 十六进制、`0NNN` 旧八进制
   - 十进制/浮点/科学计数 → 数字
   - 其它 → **原样字符串**（所以 `image=bg_med` 不用引号也能用；带空格/逗号就必须引号）

### 1.5 台词文本的渲染前处理（【SP】`Qi()`；【Sim】`fun_txt_format()`）

- **字面量反斜杠 n（两个字符 `\` `n`）是换行**，渲染前替换成真换行。
  - 【SP】`e.replaceAll(String.raw`\n`, '\n')`，然后进富文本解析；
  - 【Sim】`t.replaceAll("\\n","<br/>")`。
  - ⚠️ **这修正了本项目旧记录「`\n` 替换成空格」**：它是**换行**，不是空格。
    替成空格会吃掉信件/诗歌/系统提示里刻意排的断行。
- 其它文本指令：`{@nickname}` → 玩家名；`{@nbs}` → 空格；`{@s}` → 删除；
  `<color=…>` → `<font color=…>`（渲染层转成富文本标签，pixi 版解析成 `{bold,color,italic,char}` 序列）。
- 台词/旁白文本在入库时**去掉首尾空白**（【数据】大量 `[name="X"]   台词` 有前导空格）。

### 1.6 空行、注释、笔误

- 【数据】全站 1,155,431 物理行中：601,661 带括号命令、376,611 台词头、122,377 裸命令、
  49,960 旁白、2,093 续行、7 行注释，其余为空白/结构行。
- 官方数据里确实存在**笔误命令**（游戏同样静默忽略）：
  `delat`(3)、`palysound`(3)、`dealy`/`delau`/`daley`/`delya`(各 2)、`stopmucis`、`musicvolune`、
  `dialo`、`dialogs`、`charslsot`、`delayt`、`delay=`、`duration`、`chaa`、`[character`（双左括号）等。
  → 解析器必须不崩、把它们记进 `unhandled`。

---

## 2. 命令表

> **重要**：任务描述里的 `Choice` / `Branch` / `Screen` / `Mosaic` / `Blur` / `cgclear` /
> `Mosaic` 等名字**不是剧本里的命令名**，而是「语义角色」或旧数据管线的内部类型名。
> 剧本里对应的真实命令是 `decision` / `predicate` / `subtitle` / `largebg` / （无）/（无）。
> 详见 §2.3 的对照表。

### 2.1 立绘 / 角色

| 命令 | 参数（默认值） | 语义 |
|---|---|---|
| `charslot` | `slot`(无) `name` `focus`(无) `duration`(0.15) `isblock` `end`(true) `posfrom`(x,y) `posto`(x,y) `poszoom`(0~1,0~1) `action`(zoom/jump/move/rotate/setpos/shake/shakemove) `scale`/`xscale`/`yscale` `afrom`/`ato` `power` `times` `random`(10【SP】/90【Sim】) `angle` `circles` `inverse` `bstart`/`bend` `focusduration` | 单槽位立绘。**不写 `slot` = 清空全部立绘**（`fadeToExit(duration*950ms)`）。带 `slot` 不带 `name` = 只重设该槽的 focus/位移/动作，**不清人**。`name=="char_empty"` = 清掉该槽的图但保留槽状态。详见 §4.2。 |
| `character` | `name` `name2` `focus`(0) `fadetime`(0.15) `block` `blackstart`/`blackend` `blackstart2`/`blackend2` `enter`/`enter2` `xpos`/`ypos` `transtype` | **旧版双人立绘**。单人 → 放 `m` 槽并清空 `l`/`r`；双人 → 放 `l`+`r` 并清空 `m`；`name` 也空 → 清全场。`focus`：0=两边都亮，1=亮左，2=亮右。 |
| `characteraction` | `type`(move/jump/shake/zoom/exit/setpos) `name`(槽位,默认 left) `fadetime`(zoom/exit 1.0，其余 0.5) `xpos`/`ypos` `power` `times` `direction`(exit 用) `stop` `scale` `block`/`isblock` | 对**已在场的槽位**做动作。`zoom` 的 `xpos`/`ypos` 是缩放轴心（0~1，默认 0.5）。 |
| `charactercutin` | `widgetID`(必填) `name` `fadestyle`(horiz_expand_center / horiz_expand_left2right / horiz_expand_right2left / vert_expand_center / vert_expand_top2buttom / vert_expand_buttom2top) `offsetx`(480) `offsety`(0) `width`(150) `height`(540) `block` `fadetime`(0.14【Sim】/0.4【SP】) `background` `align` | 立绘特写/CG 切片。`widgetID` 缺省 = **清空所有 cutin**。`offsetx/offsety/width/height` 是以 1280×720 为基准的像素（旧版实现乘 0.75 落到 960×540 舞台）。 |
| `interlude` | `channel`(0) `name` `type`(bg/char/uichar) `maskid`(`ui_cutin_mask_horizon`/`ui_cutin_mask_vertical`) `slot` `direction` `size` `offset` `pfrom`/`pto` `sfrom`/`sto` `afrom`/`ato` `duration` `clear` `block` `char` `icharpos` `icharscale` | 插叙/遮罩带（在 masker 层上开一条通道）。【未定】完整视觉没逆全，只确认参数与 `size/offset` 的 ×0.75 换算。 |
| `withdraw` | `id` `fadetime` | 角色退场（战斗侧动画）。前端基本无法还原。 |
| `playanim` | `id`/`enemyAliasId` `anim` `dir` `loop` | 官方骨骼动画播放，前端无法还原。 |

### 2.2 背景 / 图像 / 组合背景

| 命令 | 参数（默认值） | 语义 |
|---|---|---|
| `background` | `image` `fadetime`(0.15) `block` `screenadapt` `xscale`/`xScale` `yscale`/`yScale` `x` `y` `width` `height` `tiled` | 背景。`image` 缺省 = **清空背景**。换图是「新图淡入 + 旧图移除」。 |
| `backgroundtween` | `duration`(0.15) `block` `xScaleFrom`/`yScaleFrom`/`xFrom`/`yFrom` → `…To` `ease` `loop` | 对当前背景做 from→to 变换。 |
| `image` | 同 `background` | CG/插图层（独立于背景）。`image` 缺省 = 清空该层。 |
| `imagetween` | 同 `backgroundtween` | 对当前 CG 做 from→to 变换；**没写 `duration` 时命令默认阻塞**（【Sim】`if(cmd_set.duration==undefined \|\| block)`）。 |
| `imagerotate` | `angle`(0) `fadetime`(0) `circles`(0) `inverse` `block` | 对当前 CG 旋转。 |
| `imgeffect` | `name`(粒子名) `image` | 图像特效（打开门之类）。无 `image` 时清层。 |
| `gridbg` / `verticalbg` / `largebg` / `largeimg` | `imagegroup`(a/b/c，`/` 分隔) `solidwidth`(920/920…) `solidheight`(720…) `x` `y` `xScale` `yScale` `fadetime`(0.15) `block` | **组合大图**：把多张图拼成一张 canvas。`*bg` 打在背景层，`largeimg` 打在图像层。整体 `matrix(1.2,0,0,1.2,…)`（旧版实现），单块尺寸乘 0.9。grid 变体按 `ceil(sqrt(n))` 分格、2 张一行。 |
| `largebgtween` / `largeimgtween` | `duration`(0.15) `block` + tween 参数 | 组合大图的位移/缩放补间。 |

### 2.3 「语义角色」→ 真实命令对照（给数据管线和渲染器看）

| 任务/旧数据里的名字 | 真实剧本命令 | 说明 |
|---|---|---|
| `Background` | `background` | — |
| `Image` / `illustration` / `image-effect` | `image` / `charactercutin` / `imgeffect` | 旧管线把 `charactercutin` 记成 `illustration` |
| `ImageTween` | `imagetween` / `backgroundtween` | — |
| `ImageFlash` | **没有**这个命令 | 旧数据把「白色 `blocker`」单独记成 `image-flash`；语义等同闪白遮罩 |
| `Character` | `character` | 旧版双人命令 |
| `charslot` | `charslot` | — |
| `cgitem` / `hidecgitem` | `cgitem` / `hidecgitem` | — |
| **`cgclear`** | **不存在** | 清道具就是 `hidecgitem`（不带 image = 清全部）。旧管线的 `cg-clear` = `hidecgitem` |
| `Blocker` | `blocker` | 纯色遮罩 + 可选图片 |
| `Curtain` | `curtain` | 方向幕布 |
| `CameraShake` | `camerashake` | — |
| `PlayMusic` / `StopMusic` / `PlaySound` / `StopSound` | `playmusic` / `stopmusic` / `playsound` / `stopsound`（+ `musicvolume` / `soundvolume`） | — |
| `Delay` | `delay` | — |
| `Dialog` | `dialog` | — |
| **`Choice`** | `decision` | 选项框（`options`/`values` 或 `option1..N`） |
| **`Branch`** | `predicate` | 分支条件（`references`，与 decision 的选择值比较） |
| **`Screen`** | `subtitle` / `div` | 全屏文本；官方数据里 `[Subtitle]` 节点的 type 就叫 `screen` |
| `HEADER` | `header` | 章节头（对白框上方标题条/黑边），**播放器不渲染**（【Sim】`return -1`，【SP】无 executor） |
| **`Mosaic`** | `largebg` | 官方数据没有 mosaic 命令；旧管线把 `largebg` 记成了 `mosaic` |
| **`Blur`** | **不存在** | 剧本里没有模糊命令 |
| `CharacterCutin` | `charactercutin` | — |
| **`PlayVoice`** | **不存在**（语音走台词头的 `bind`【Sim】/ 外部语音表） | 见 §5 |
| `Mosaic`→`mosaic-tween` | `largebgtween` | — |

### 2.4 CG 道具（`cgitem` = 覆盖全屏的可动图片，**不是** CG 层）

| 命令 | 参数（默认值） | 语义 |
|---|---|---|
| `cgitem` | `image` `id` `style`(cg/blocker) `layer`(0) `width` `height` `pfrom`/`pto`(x,y) `pduration`(0) `pdelay`(0) `sfrom`/`sto`(1) `sduration`(0) `sdelay`(0) `rfrom`/`rto`(度) `rduration`(0) `afrom`/`ato`(1) `aduration`(0) `adelay`(0) `cfrom`/`cto`(r,g,b,a) `ease`(Linear) `block` | 道具图。**key = `image` + (`_`+`id`)**，用于后续定点清除。位置/缩放/旋转/透明度/颜色各有独立的延迟+时长，互不串。`style=blocker` 时不动画化图片本身（当遮罩贴图）。 |
| `hidecgitem` | `image` `id` `duration`(0.13) `fadetime` `ease`(Linear) `block` | 清除道具。**不带 image/id = 清空所有道具**。只有带 key 时 `block` 才生效。 |
| `cgitemshake` | `image` `id` `duration`(负=无限) `stop` `fadeout` `randomness`(90) `vibrato`(10) `xstrength`(1) `ystrength`(0) `block` | 道具抖动；`stop=true` 停抖。 |
| `showitem` | `image`(必填) `fadetime`(0.16) `block`(默认 **true**) `fadestyle` `style` `offsetx` `width` `layer` | 居中展示一件道具（带白框），**默认阻塞**。 |
| `hideitem` | `fadetime`(0.16) `block` | 清全部道具。 |

### 2.5 遮罩 / 幕布 / 镜头 / 焦点

| 命令 | 参数（默认值） | 语义 |
|---|---|---|
| `blocker` | `a`(1) `r`(0) `g`(0) `b`(0) `fadetime`(0.4【SP】/0.2【Sim】) `block` `afrom`/`rfrom`/`gfrom`/`bfrom`(=当前值) `image` `inverse` `style`(default/slider/verticalslider) | 全屏纯色遮罩，`a` 是不透明度（0~1），`r/g/b` 是 0~255 颜色。`a=1,r=g=b=0` 黑场；`a=1,r=g=b=255` 闪白。给了 `image` 时 `a` 反相（`a=1` 表示透出图片）。 |
| `curtain` | `direction`(0/1/2/4/5/6) `fillfrom`(1) `fillto`(0) `fadetime`(0.4) `a`(1) `afrom`/`ato` `grad` `block` | 方向幕布：黑边沿某方向压进来。**不带 direction = 清空所有幕布**。`fillfrom/fillto` 是 0~1 的填充比例。 |
| `camerashake` | `duration`(负数=无限) `xstrength`(1) `ystrength`(0) `randomness`(90) `vibrato`(10) `fadeout` `stop` `block` | 镜头抖动。【Sim】把 `xstrength/ystrength` ×0.75 后按 `{-1,-0.707,0,1,0.707}` 五档随机偏移，每 `1000/vibrato` ms 跳一次，共 `duration*vibrato` 次。 |
| `cameraeffect` | `effect`(Grayscale / Colorinverse / Chaos) `amount`(1) `initamount` `fadetime`(0.4) `keep` `block` | 全屏滤镜。`Chaos` 官方也明确不支持；`Colorinverse` 只切开关；`Grayscale` 补间 `amount`。`keep=false` 结束后归零。 |
| `focusout` | `id` `type` `from` `to`(0) `duration`(0) `block` | 景深/失焦（对某个 id）。【未定】具体视觉参数。 |
| `focusparam` | 任意 | 焦点参数设置。【未定】 |
| `multiline` | `name` `end`(false) `delay` + 行尾文本 | 多行台词：文本**累加**到同一屏，`end=true` 收尾。 |
| `dialog` | `name` `fadetime` `block` + 行尾文本 | 裸 `[Dialog]` = **清空并收起对白框**；带尾文本时等价于一句台词（`name` 作说话人）。 |
| `aside` | 同 dialog | 对白框里靠左的「旁注」版式（`MESSAGE_ASIDE_LEFT`）。 |
| `endtip` | `block`(true) | 结算提示。播放器会自动补一条。 |
| `subtitle` | `text` `x` `y` `size`(18) `width`(675) `alignment`(left/center/right) `delay`(0.03) `fadetime` `block` `multi` | 全屏字幕（官方数据里 type=`screen`）。**无 `text` = 清空所有字幕**。 |
| `sticker` | `id`(必填) `text` `x` `y` `size`(18) `width`(675) `alignment` `delay`(0.03) `duration` `multi` `block` `fadestyle` `afrom`/`ato` | 具名字幕贴纸（可单独清除/补间）。`text` 空 = 删该 id。 |
| `stickerclear` | — | 清全部 sticker（200ms 淡出）。 |
| `stickertween` | `id` `duration` `x` `y` `scale` `afrom`/`ato` | 贴纸补间。 |
| `timersticker` | `x` `y` `size`(18) `time`(-1=正计时) | 秒表贴纸。 |
| `timerclear` | `duration` `ato`(0) | 秒表淡出。 |
| `animtext` | `id` `name` `style` `pos` `block` | 逐字动画文本（`<p=N>…</>` 分句）。 |

### 2.6 音频

| 命令 | 参数（默认值） | 语义 |
|---|---|---|
| `playmusic` | `key`(必填) `intro` `volume`(1【SP】/0.4【Sim】) `crossfade`(0.4) `delay`(0) `block` | BGM。有 `intro` 时先播 intro、结束后接 `key` 循环；无 intro 直接循环。**重播会先停旧的**。 |
| `stopmusic` | `fadetime`(1) | 淡出停止。 |
| `musicvolume` | `volume`(1) `fadetime` | 淡变音量（【Sim】`volume*0.5` 上限 1）。 |
| `playsound` | `key`(必填) `channel` `volume`(1) `loop`(false) `delay`(0) | 音效。`loop=false` 播完自动移除；`channel` 决定同通道互斥。 |
| `stopsound` | `channel` `key` `fadetime`(1) | 停某通道/某个音效。 |
| `soundvolume` | `channel` `volume`(1) `fadetime` | 音效音量。 |

> 音量语义两版不一致：旧 DOM 版统一 `volume*0.5` 且缺省 0.4；新版把 `volume` 原值交给
> 音频模块。**实际增益映射【未定】**，建议渲染器按 `volume` 原值做线性、并在设置里留总音量。

### 2.7 流程 / 分支 / 系统

| 命令 | 参数 | 语义 |
|---|---|---|
| `delay` | `time`(秒) `block` | 阻塞等待。**这是「演出节奏」的唯一时间源**，其它 `duration/fadetime` 只影响该条命令自己的动画。 |
| `decision` | `options`(`;` 分隔) `values`(`;` 分隔) 或 `option1..N`/`value1..N` | 选项框。选择值写入 `system.decision.select`（【Sim】），后续 `predicate` 用 `references` 命中才继续。 |
| `predicate` | `references`(值列表，逗号分隔；空=无条件) | 条件分支/汇合点。`references` 不含当前选择值 → 该分支被跳过（【Sim】用 `includes` 判断）。 |
| `header` | `key` `is_skippable` `fit_mode`(BLACK_MASK/DEFAULT) `is_tutorial` `is_autoable` `actId` `npcId` `is_video_only` … | 章节头。**播放器不渲染**，但影响「能否跳过/能否自动/黑边」。 |
| `theater` | `mode`(bool) | 影院模式（隐藏按钮、禁自动）。 |
| `skipnode` | `mode`(skip/nofirstskip) | 跳过节点控制。 |
| `video` | `res` `time` `block` | 全屏视频，播完自动前进。 |
| `end` / `save` / `title` / `warp` / `gotopage` / `gotostage` | 若干 | 系统/存档/跳转，播放器忽略。 |
| `effect` / `bgeffect` | `name`(粒子) `layer` `x` `y` | 官方粒子特效，前端无法还原（可忽略或占位）。 |
| `emoji` | `emoji` `target` `x` `y` | 角色头顶表情气泡。 |
| `tutorial` | `focusX/Y/W/H` `animStyle` `focusStyle` `black` `protectTime` `dialogHead` `dialogX/Y` `tileX/Y` + 行尾文本 | 新手教程气泡（带高亮挖孔），**文本在行尾**。 |
| `popupdialog` | `dialogHead` + 行尾文本 | 带头像的弹窗台词。 |
| `voicewithin` | `head` `delay` + 行尾文本 | 内心独白（`head` 是说话人头像）。 |
| `div` | 行尾文本 | 章节分隔（`[Div] Part.01`）。 |
| `narration` | `delay` + 行尾文本 | 旁白（等价于无 `[...]` 的整行）。 |
| `inputblocker` | `blockInput` `black`(0~1) | 输入阻断 + 可选压黑。 |
| 玩法命令 | `battle.*`、`summonenemy`、`summontrap`、`camerafocusto`、`crisisv2.*`、`sandbox*`、`building.*`、`autochess.*`、`carving.*`、`tutorial`(无文本时) 等 | 战场/沙盒/UI 操作，**不在演出层渲染**。 |

【数据】全站命令频次 top 20：`charslot` 203,624；`character` 134,490；`delay` 77,527；
`blocker` 74,641；`dialog` 68,770；`playsound` 42,280；`background` 17,322；`camerashake` 14,777；
`stopmusic` 10,750；`playmusic` 9,034；`subtitle` 8,255；`image` 6,408；`sticker` 6,017；
`predicate` 5,651；`characteraction` 4,786；`decision` 4,607；`stopsound` 3,823；
`header` 3,279；`cameraeffect` 2,171；`bgeffect` 2,008。

---

## 3. 坐标系

**逻辑舞台固定 1280×720**（【SP】`X=1280`，`sceneCamera.filterArea=(0,0,1280,720)`）。
旧 DOM 播放器把舞台做成 960×540 的 div，所有剧本坐标 **×0.75** 后使用
（【Sim】`pos_multiply = 0.75`，`base_width=960`，`base_height=540`）。
两者等价：下面公式一律用 1280×720 表述，旧实现里把 440/640/840/720 换成 330/480/630/540 即可。

- 原点在**左上角**，x 向右、y 向下（pixi 屏幕系）；而**剧本里的 `y` 向上为正**，
  所以凡是 `y` 参与定位的地方都会取负号（`-pos.y`、`-y*0.75`、`matrix(...,-py)`）。

### 3.1 立绘（【SP】`attachSlotArt`，【Sim】`charPos`）

槽位横坐标（【SP】`Ua = {l:440, m:640, r:840}`）：

```
x = slotX - width/2 + meta.pos.x
y = 720   - height/2 - meta.pos.y
```

- `width/height` = 该立绘的 `size`（来自角色表 `data.link[key].size`，不是贴图原始尺寸；
  贴图会先按 `size/sourceSize` 缩放）。
- `meta.pos` 同表的 `pos`（角色自带的构图偏移）。
- 槽位别名：`l|left|char_left`、`m|middle|center|c|char_middle`、`r|right|char_right`。
- 实测（【Sim】960 系）：`330/480/630 - sx/2 + pos.x*0.75`，`540 - sy/2 - pos.y*0.75`。
- 立绘在槽内的变换原点：旧 DOM 用 `transform-origin: center bottom`；
  新版把立绘放在 slot 容器里、容器矩阵做位移/缩放，`zoom` 的轴心由 `poszoom`（0~1）给出。
- **进场方向** `enter=l/r/up/down`：先偏移 ±1280（旧版 ±960）或 ∓720，再在 `fadetime` 内归位。
- 阵营/站位固定：`l` 在左、`m` 在中、`r` 在右；`character` 双人时 **左=name、右=name2**。

### 3.2 背景（【SP】`xi()`，【Sim】`background` 分支）

1. 取图片固有尺寸 `(iw, ih)`，再乘 `width/height`（缺省 1；旧版还认 `xscale/yscale` 别名）→ `(u, d)`。
2. 按 `screenadapt` 决定最终尺寸（**1280×720 基准**）：

| `screenadapt` | 条件 | 结果 |
|---|---|---|
| `fill` | — | 拉伸铺满：`1280 × 720`（变形） |
| `width` | — | 宽对齐：`w=1280`，`h=d*1280/u` |
| `height` | — | 高对齐：`h=720`，`w=u*720/d` |
| `coverall` | `u/d > 16:9` | `h=720`，`w=u*720/d`（更宽 → 上下铺满、左右被裁） |
| `coverall` | `u/d < 16:9` | `w=1280`，`h=d*1280/u` |
| `showall` | `u/d > 16:9` | `w=1280`（上下留黑） |
| `showall` | 其它 | `h=720`（左右留黑） |
| 缺省 | — | 原始尺寸 × 缩放，居中 |

3. 图片**居中**于舞台（`(1280-w)/2, (720-h)/2`），再叠加 `x, y` 平移
   （`x` 向右、`y` 向上：屏幕上 `-y`）。旧 DOM 版把平移写在 `matrix(1,0,0,1,x*0.75,-y*0.75)` 里。
4. 【Sim】旧播放器**强行**把 `Background` 的 `screenadapt` 改成 `"coverall"`（忽略剧本值）；
   【SP】尊重剧本值。→ 以【SP】为准。
5. 【数据】`background` 里 `screenadapt` 出现 15,854 次 / 16,407 次带参调用，
   值只有 `coverall`（另有笔误 `cvoerall`）；`image` 里也以 `coverall` 为主。
6. 切图：新图淡入，动画结束时移除旧图；`fadetime=0` 直接替换。

### 3.3 CG / 插图（`image` 层）

同 §3.2，独立图层，默认不强制 `coverall`（不写 `screenadapt` 就是 1:1 × 缩放、居中）。
`imagetween` 的 `x/y/xScale/yScale` 是**相对当前**的绝对目标值（from 缺省=当前值）。

### 3.4 CG 道具（`cgitem`）

- 位置：`pfrom/pto` 是 `x,y`（1280 基准，**y 向上**）；`pdelay` 后开始、`pduration` 内补间。
- 缩放：`sfrom/sto`（倍数，缺省 1）；旋转：`rfrom/rto`（度）；透明度：`afrom/ato`（0~1）。
- `layer` 是同一道具层内的排序值（旧数据按 `layer` 排 z）。
- 尺寸缺省用图片原始尺寸（旧数据里 `width/height=0` 表示用原图）。
- 这与「CG 层」是**两张不同的层**：`cgitem` 在 `cgItems` 容器，位于场景之上、视频之下。

### 3.5 全屏文本（`subtitle` / `sticker` / `timersticker`）

- `x/y` 是 1280 基准（旧版 ×0.75），`y` 从顶部算（这里**不取负**，因为它是 DOM/pixi 的布局位置）。
- `size` 是字号（旧版 ×0.75 落到 960 舞台），`width` 是换行宽度。
- `alignment=center/right` 时用「实测文本宽度」算左内边距来对齐（`padding-left`）。
- 讲台词的对白框版式见 §3.6。

### 3.6 对白版式（【SP】常量；1280×720）

| 常量 | 值 | 用途 |
|---|---|---|
| `BOTTOM_HEIGHT` | 182 | 底部对白区高度 |
| `MESSAGE_TOP` | 93.5 | 正文顶边距（从底部算：`y = 720 - 93.5 = 626.5`） |
| `MESSAGE_WIDTH` | 735 | 正文换行宽度 |
| `MESSAGE_LEFT` | 23.88 | 正文左边距（`x = 1280*0.28 + 23.88 = 382.28`） |
| `MESSAGE_ASIDE_LEFT` | -86 | `aside` 版式的左边距（`x = 1280*0.28 - 86`） |
| `MESSAGE_ANCHOR_X` | 0.28 | 正文横向锚点比例 |
| `MESSAGE_MAX_HEIGHT` | 89 | 正文超过这个高度就整体上移 `h-89` |
| `NAME_LEFT` / `NAME_WIDTH` | 20.7501 / 312.3 | 名字块（右对齐，`x = NAME_LEFT+NAME_WIDTH = 333.05`） |
| `NAME_TOP` | 84.9 | 名字基线（`y = 720-182+84.9`） |
| `NAME_MAX_HEIGHT` | 65 | 名字超高上移 |
| `NAME_FONT_MAX/MIN` | 30 / 25 | 名字字号自适应区间（从 30 往下试到宽度 ≤ 312.3） |
| 正文字体 | `fontSize 24 / weight 500 / fill #ffffff / NotoSansHans-Medium` | |
| `HIDE_FADE_MS` | 150 | 对话框淡出 |

`endtip` 版式不做「超宽扩展一档字号」，其它版式超宽时 `wordWrapWidth += fontSize`。

### 3.7 幕布（`curtain`）

- `direction` 数值 → 旧实现映射成 CSS 线性渐变角度：
  `0→180deg, 1→225deg, 2→270deg, 4→0deg, 5→45deg, 6→90deg`（【Sim】`dire_map`）。
- `fillfrom` / `fillto` 是 0~1 的填充比例，渐变处画 `black N% → transparent N%`；
  `fadetime` 内从 `fillfrom` 线性走到 `fillto`，同时 `opacity` 从 1 走到 `a`。
- 【SP】改成画多边形色带（`grad` 开关 + 羽化边 + 方向向量），方向语义一致。
- 【未定】1280×720 下的精确几何（阈值/羽化宽度）没有完全逆出。

---

## 4. 状态机

### 4.1 `focus` —— 是「这次 charslot 命令的属性」，但结果**留在槽位上**

- `focus` 只在 `charslot` 里出现，值可以是 `all` / `none` / `l,m` / `m` / `r` …
- 【SP】**缺省或 `all` → `{l,m,r}` 全亮（= 不压暗任何人）**；
  `none` → 空集（全部压暗）；其余按逗号取子集。
- 压暗的实现是给**不在集合里的槽位**加 `unfocus`（【Sim】`.unfocus{brightness:50%}`），
  或在 pixi 里给该 slot 的 `brightness` 设 0.5（【SP】）。
- 关键点：**它是槽位上的持久状态**。后续没有 `focus` 的 `charslot` 会把它**重置为全亮**
  （因为缺省 = 全亮），所以「上一句的 focus 残留」在新版里不会发生；
  真正会残留的是「某槽位被压暗后，后面只清人不重设 focus」。
- ⚠️ 【Sim】旧 DOM 版行为**不同**：`if(!cmd_set.focus) temp.f = cmd_set.slot;`
  —— 有 `name` 但没写 `focus` 时，它把 focus 当成当前 slot（只亮新上场的那个）。
  → **两个实现不一致，以【SP】为准**（本项目渲染器此前「缺省就清 focus」的修法方向是对的）。
- 【数据】`charslot` 中带 `focus` 的 104,569 次 / 带 `name` 的 159,482 次
  → 约 45% 的立绘命令不写 focus，这正是两种解释会分叉的地方。

### 4.2 `charslot` 的空参数 = 清场（已证实）

```
[charslot]                              → 清空全部立绘（fadeToExit(duration*950ms)，duration 默认 0.15）
[charslot(slot="m", name="char_empty")] → 空占位：清掉 m 槽的图，槽容器/变换状态保留
[charslot(slot="m")]                    → 只重设该槽的 focus / 位移 / 变换，**不清人**
[charslot(slot="r", action="zoom", …)]  → 对已在场的角色做动作，**不清人**
```

【Sim】证据：`if(!temp.p){ temp.o.children().fadeToExit(temp.t*950); … }` —— **只有不带 slot 才清**；
带 slot 时后面无论有没有 name 都走 focus/action/transform 分支，只有 `name` 存在才画新图。
【SP】证据：`if(!a) return {animation: clearCharacters(undefined, fadeMs, finishCommand)}`；
name 为空时 `nativeKey` 为 undefined，`applySlotUpdate` 里 `!n && (e.nativeKey||e.characterKey) && clearSlot(...)`
不成立 → 不清理。
【数据】全站：`slot+name` 159,478；**无 slot（清全场）32,990**；带 slot 不带 name 11,169
（其中 `focus="all"` 重设压暗 9,901、`action` 抖动/缩放/跳跃 1,267）。
⚠️ 早期实现把「带 slot 不带 name」当成清该槽是**错的**：会把正在抖动的角色删掉。
清单个槽要用 `name="char_empty"`。

### 4.3 `cgclear` 与 `hidecgitem` 的区别

- **剧本语料里没有 `cgclear` 这个命令**（0 次）。
- 清道具一律是 `hidecgitem`：不带 `image/id` = 清**所有** `cgitem`；
  带 `image`/`id` = 只清那个 key（key = `image` + `_` + `id`）。
- `[Image]`（裸）清的是 **CG/插图层**，`[hideitem]` 清的是 `showitem` 层，
  三者是三个不同的容器，不能互相替代。
- 旧数据管线把 `hidecgitem` 记成 `cg-clear`；把「清 CG 层」也塞进了同一个 type，
  这正是本项目「cg-item 不清场」bug 的来源：**清 CG ≠ 清道具 ≠ 清 showitem**。

### 4.4 `Blocker` 的 `a/r/g/b/fadetime`

- 语义：全屏矩形遮罩，`background-color: rgba(r,g,b,a)`，`transition: background-color <fadetime>s linear`。
- 默认 `a=1, r=g=b=0`（黑场）；`fadetime` 缺省 0.4s（【SP】）/ 0.2s（【Sim】，注释说 12 帧）。
- `a` 被钳到 ≤1。**给了 `image` 时 `a` 取反**（`a=1` 表示看到图、`a=0` 表示被图遮住）。
- 颜色分量是 0~255（剧本里 `r=255,g=255,b=255` 就是闪白）。
- `block=true` 时该命令阻塞 `fadetime` 秒。
- 【数据】`rfrom/gfrom/bfrom/afrom` 各出现约 990 次 → 支持从「当前色」补间到目标色。

### 4.5 动画时序：`duration` / `fadetime` / `delay` / `block`

| 参数 | 单位 | 归属 | 说明 |
|---|---|---|---|
| `duration` / `fadetime` | **秒** | 该条命令自己的动画 | 只影响本命令；不同命令各用各的 |
| `delay`（命令参数） | **秒** | 播放前等待 | 音频命令的 `delay` 是「延迟播放」，`delay` 命令的 `time` 是「阻塞等待」 |
| `pdelay/pduration` 等前缀参数 | 秒 | 道具的分通道动画 | `cgitem` 的位置/缩放/旋转/透明度各有一套 `*delay` + `*duration` |
| `block` / `isblock` | 布尔 | 是否阻塞剧本推进 | 缺省 false（`showitem` 例外，默认 true） |

- 时间换算：`ms = 秒 × 1000`。旧 DOM 版在淡入淡出里用 `×950` 而不是 `×1000`（历史遗留），
  两版在这一点上差 5%，**以 `×1000` 为准**。
- 叠加关系：`block=true` 的命令 = 「等这条动画结束再读下一行」；
  `block=false` 的命令 = 「立刻读下一行，动画并行跑」。
  所以同一时刻可以有多条互不相关的补间在跑（视频/音频/立绘/道具各一条）。
- 打字机：每字 `delay.word`（默认 30ms）；一句话打完后的自动等待
  `now.length*per + common`（`per=50`，`common=1500`，【Sim】`delay.set()` 调）；
  若有语音则等语音播完。`dialogsetting` 可改这三个值。

### 4.6 其它会「残留」的状态（必须显式清）

| 层 | 清空命令 | 备注 |
|---|---|---|
| 立绘 | `[charslot]` / `[character]`(无 name) | 逐槽清：`[charslot(slot="x")]` |
| 背景 | `[Background]` | 无 image |
| CG 层 | `[Image]` | 无 image |
| 道具层 | `[hidecgitem]` / `[hideitem]` | 注意是两层 |
| 对白框 | `[Dialog]` | 清名字+正文并收起 |
| 字幕 | `[subtitle]` / `[Div]`? / `[stickerclear]` | `[subtitle]` 不带 text |
| 幕布 | `[curtain]` | 不带 direction |
| 遮罩 | `[Blocker(a=0,…)]` | 用 a=0 而不是删元素 |
| 镜头/滤镜 | `[camerashake(stop=true)]` / `[cameraeffect(keep=false)]` | — |

---

## 5. 图层顺序（z 序，从下到上）

【SP】`Di` 图层容器 + `Ti` z 值：

| 序 | 容器 | z | 内容 |
|---|---|---|---|
| 1 | `background` | 1 | `[Background]` |
| 2 | `gridBackground` | 2 | `[gridbg]` / `[largebg]` / `[verticalbg]` |
| 3 | `avgDisplayBackground` | — | `[avgdisplay]` 背景位 |
| 4 | `characters` | 61 | 立绘（槽位内部顺序 `m → l → r`，后加的在上） |
| 5 | `avgDisplayCharacter` | — | `[avgdisplay]` 角色位 |
| 6 | `images` | 121 | `[Image]`（CG/插图） |
| 7 | `showItems` | 130 | `[showitem]` |
| 8 | `avgDisplayCg` | — | `[avgdisplay]` CG 位 |
| 9 | `cutins` | 180 | `[charactercutin]` |
| 10 | `cgItems` | 180 | `[cgitem]`（独立容器，在 `sceneCamera` 里排在 `scene` 之后） |
| 11 | `video` | 353 | `[video]` |
| 12 | `blocker` | — | `[blocker]`（`world` 的直接子级，在场景之上） |
| 13 | `animTexts` | — | `[animtext]` |
| 14 | `curtains` | — | `[curtain]` |
| 15 | `ui` | — | 对白框、字幕、decision 按钮、秒表、剧场标签 |

补充：`bgover=10`（背景之上的旧式覆盖层）、`charover=70`、`cgover=131` 是给
`largebg`/旧数据的分层预留档位；`Ti` 里 `cgitem` 与 `cutin` 同为 180，
实际上下关系由容器挂载先后决定（`scene` 内先 cutins，`sceneCamera` 里 cgItems 在后 → cgItems 在上）。

旧 DOM 版（CSS）等价顺序：`#sys_back(0) < #sys_char/#sys_item/#sys_image/#sys_cutin(1) <
#sys_blocker/#sys_masker/#sys_subtitle(2) < #sys_dialog(2，z 相同但 DOM 在后) <
#sys_clicker/#sys_decision(3)`。

---

## 6. 语音与台词关联

- 台词行的说话人只来自**行首**：`[name="X"]正文` → 说话人 `X`。
- 剧本里**没有 `PlayVoice` 命令**；语音由外部语音表（按 scene + 行号）对齐，
  或由台词头的可选参数携带：
  - 【Sim】`[name="X" bind="..."]` 会播一条音频（`fun_audio_create(getAudioUrl(bind), {id:'dialog_audio'})`），
    自动模式下随后等语音播完再翻页（`txt_stop()` 用 `voice.duration - currentTime`）。
  - 【数据】`bind=` 在全站剧本里出现 **0 次** —— 官方文本数据不带语音引用，
    语音必须由外部语音表（scene + 行号）对齐。
- `[VoiceWithin]`/`[popupdialog]`/`[tutorial]` 的 `head`/`dialogHead` 是**头像 id**
  （`$avatar_xxx` / `npc_xxx_1`），不是立绘 id；渲染器可据此挑头像。
- 多行 `[multiline]` 会把多行文本累加进同一个对白框，`end=true` 收尾。

---

## 7. 与已知事实的核对

| 已知事实 | 结论 |
|---|---|
| `x = slotX - width/2 + pos.x`，`y = 720 - height/2 - pos.y` | ✅ 完全一致（【SP】`attachSlotArt`） |
| 槽位 `l=440, m=640, r=840` | ✅ 完全一致（【SP】`Ua`） |
| 对话版式常量 `MESSAGE_TOP=93.5 … NAME_FONT_MIN=25`、正文 `24/500/#ffffff/NotoSansHans-Medium` | ✅ 全部一致（【SP】`io` 常量与正文样式） |
| 台词换行是字面量 `\n`，渲染前替换成**空格** | ❌ **替换成换行**，不是空格（【SP】`replaceAll(String.raw`\n`, '\n')`；【Sim】`replaceAll("\\n","<br/>")`） |
| `[hidecgitem]` 与 `[cgclear]` 是不同命令 | ⚠️ 半对：`hidecgitem` 存在（清道具层），**`cgclear` 在语料里不存在**（0 次）。旧数据管线的 `cg-clear` 就是 `hidecgitem` |

其它被这次逆向推翻/修正的既有理解：

1. **`focus` 缺省 = 全亮（不压暗）**，不是「亮当前 slot」。旧 DOM 播放器是后者，新版是前者。
2. **`[charslot]` 裸命令是清场**（30,349 次），必须实现。
3. **`cgitem` 的 key 是 `image` 或 `image_id`**，`hidecgitem` 用同一个 key 定点清除；
   `hidecgitem` 不带参数才清全部。
4. **道具层有三套**：`cgitem`（全屏可动图）、`showitem`（居中带框道具）、`charactercutin`（切片特写），
   各自的清除命令不能混用。
5. **`Background` 与 `Image` 是两层**，`screenadapt` 缺省行为不同（旧 DOM 版强行 coverall）。
6. **`Delay` 是唯一的节奏源**，`fadetime/duration` 只影响单条动画。
7. **命令名大小写不敏感**（注册表 `toLowerCase()`），参数名新版**大小写敏感**但剧本里大量笔误。
8. **`\` 续行**（2093 处）、`//` 注释、`[name=X]` 无引号台词头都要处理。

---

## 8. 未确定清单（不要当成事实）

1. **`screenadapt` 的平移合成顺序**：新版 sprite `anchor .5` 且 `position.set(0,0)`，
   容器平移的先后没有逆全 —— `x/y` 是缩放前还是缩放后的偏移【未定】；
   旧 DOM 版是「先居中、再用 matrix 平移」（本项目的实现按这个）。
2. **幕布在 1280×720 的精确几何**（多边形带、羽化宽度、`grad` 的色带分段）【未定】；
   只确认方向编号、`fillfrom/fillto`、`a/afrom/ato`、`fadetime` 语义。
3. **`interlude` 的视觉**：参数表齐了（`channel/type/maskid/size/offset/pfrom...`），
   但 `ui_cutin_mask_horizon|vertical` 之外的 mask 组合【未定】。
4. **`focusout` / `focusparam`**：只有参数名与默认值（`duration=0`、`to=0`、`block=false`），
   景深/模糊的视觉参数含义【未定】。
5. **`Blocker` 的 `style=slider|verticalslider` 与 `inverse`** 的具体画面【未定】。
6. **音量映射**：旧版 `×0.5`、新版原值，实际增益【未定】。
7. **`cgitem` 的 `style=blocker`** 与 `cfrom/cto` 颜色补间的合成（与 `blocker` 层的关系）【未定】。
8. **`avgdisplay` / `animtext` / `spellsticker` 的版式**（坐标系只到「1280 基准 ×0.75」）【未定】。
9. **`characteraction` 的 `zoom/exit` 细节**：`xpos/ypos` 轴心、`exit` 的 ±1920/±480 偏移
   只在新旧两版各有实现，两版数值不同（【Sim】`±1920`、`±480`）【未定】。
10. **`largebg` 拼图的 0.9 系数与 1.2 整体缩放**只来自【Sim】，新版用另一套网格布局【未定】。
11. **`playanim` / `withdraw` / `emoji` / `effect` / `bgeffect`** 需要官方骨骼/粒子资源，
    前端无法还原；只保证参数与意图被记录下来。
12. **`Mosaic` / `Blur` 命令不存在**：若旧数据里出现 `mosaic`，那是 `largebg` 的别名；
    `Blur` 没有任何对应实现。

---

## 9. 参考实现（本项目）

- `pipeline/prts_script.py` —— 纯 Python 解析器，把上述规则实现为：
  `split_lines()`（续行/注释/空行）→ `parse_line()`（正则 + 三种行）→
  `parse_args()`（顶层逗号 + 首 `=` + 类型推断）→ `HANDLERS`（命令 → cue）→
  `CueBuilder`（行序 cue 列表 + `unhandled` 统计）。
- 输出 cue 字段对齐 `web/app.js` 的 `applyCue`（`type` 取值同 `CUES` 常量）：
  `background / image / image-tween / image-effect / slot / slot-update / actors / cg-item /
  cg-clear / mosaic / mosaic-tween / item / item-clear / blocker / curtain / camera-shake /
  camera-effect / music / music-volume / sound / sound-stop / sound-volume /
  dialogue / screen / choice / branch / delay / header / sticker / subtitle / video …`
  其中 `slot-update` 是本实现新增的「只改动作/焦点，不动图」的类型（`applyCue` 遇到未知
  `type` 会安全跳过；若渲染器支持，应把它按 §4.2 应用到已有槽位）。
- 自检：
  ```bash
  F:/commuting/envs/glm/Scripts/python.exe pipeline/prts_script.py \
      data/story/activities/act53side/level_act53side_08_beg.txt --stats
  F:/commuting/envs/glm/Scripts/python.exe pipeline/prts_script.py --corpus data/story --top 30
  ```

### 全站实测（5777 个剧本；`data/story` 目录共 5778 个文件 = 5777 `.txt` + `story_variables.json`）

| 指标 | 值 |
|---|---|
| 解析成功 | 5777 / 5777（0 失败，单文件 ≤ 25ms） |
| cue 总数 | 1,155,530 |
| 台词 + 全屏文本 | 430,984 + 6,077 |
| 立绘 cue | `slot`（上人/清场/占位）192,457 + `slot-update`（只改动作/焦点）11,167 + `actors`（旧版双人）134,490 |
| 选项 / 分支 | `choice` 4,607 / `branch` 5,651 |
| 未识别命令 | 103 种 / 2,818 次 = 玩法侧 meta 2,757 次 + 真未知 61 次（全为数据笔误） |
| 未识别占比 | 0.39%（2,818 / 725,285 条命令行；占全部 cue 的 0.24%） |

### 本次实测的 4 项验证

| # | 验证 | 结果 |
|---|---|---|
| 1 | `level_act53side_09_end.txt`（TO-9 行动后） | 629 cues：台词 260 / 立绘 172+15 / 背景 10 / CG 6 / 道具 5 / 清道具 4 / 音乐 9；未识别 0 |
| 2 | `level_act53side_08_beg.txt`（TO-8 行动前） | `cgitem_76_i16_3` 在 L197 出现 1 次，L258 与 L397 被 `[hidecgitem]` 清掉（`cg-clear`，`clear_all=true`）；400 cues，未识别 0 |
| 3 | 随机 20 个剧本（stratified：主线/活动/干员密录/档案/肉鸽/教程/简中信息，seed=20261127） | 20/20 解析成功、0 崩溃、0 未识别；最大 1000 cues / 20ms |
| 4 | 全站 5777 个 `.txt` | 5777/5777 成功，0 失败；未识别 103 种 / 2,818 次（meta 2,757 + 笔误 61） |
