# 全量立绘镜像报告（2026-11-27）

目标：把 `data/assets/character.json` 里**全部 1872 组**立绘镜像到本地，
让任意章节断网也能渲染立绘。工具：`pipeline/fetch_assets.py --all-chars`。

## 1. 采样推算 vs 实际

先 `--all-chars --sample 20` 真下 20 组（等距抽组名）做预估：

| 指标 | 采样值 |
|---|---|
| 样本 | 20 组 / 37 张 PNG（新下 34 张） |
| 平均单文件 | **410.8 KB**（中位 331.4 KB，146.9 KB – 1.5 MB） |
| 样本吞吐 | 7.88 req/s、3.15 MB/s（并发 4，间隔 0.12s） |
| 全量张数 | 1872 组 -> **3440 张**（按真实文件去重） |
| 推算总体积 | 1.4 GB，剩余 1.3 GB |
| 推算耗时 | ≈ 396 s（节流下限 378 s） |

**注意张数口径**：任务里说「约 13447 个变体」其实是 `character.json` 的
`array` 条目数（13453 条，`datas_char` 键 13447 个）——大量表情/差分共用同一张
底图（`$N` 身体变体），**真实 PNG 只有 3440 张**，所以体积是 1.8 GB 而不是好几个 GB。

实际结果与推算基本一致：

| | 推算 | 实际 |
|---|---|---|
| 张数 | 3440（待下 3119） | 3440（新下 3117，跳过 323） |
| 体积 | 剩余 1.3 GB | **1.79 GB**（比推算大 37%，因为大图偏多） |
| 耗时 | ≈396 s | **403 s**（7 批，含校验/落盘） |
| 平均 | 410.8 KB | 601 KB（实际全量均值，样本偏小） |

## 2. 实际下载

- **新下 3117 张立绘 / 1.79 GB / 403 s**（7 批 × 300 组），失败 **0**、缺 **0**、坏文件拦截 **0**
- 立绘文件总数 **3441**（3440 + 引擎用的 `char_empty` 24×24 空白底）
- `data/assets` 总体积 **6.5 GB / 9061 个文件**（立绘 1.8 GB、背景 715 MB、CG 2.7 GB、音频 1.3 GB）
- `manifest.json` 8976 项 / 6.6 GB

失败清单：`data/assets/missing_characters.json` —— **0 条**（上游没有缺任何一张立绘）。
另补了 **188 张老 CG 背景**（只在 `media.prts.wiki`，torappu CDN 没有，原本会让老章节断网发白）：
93.6 MB，0 失败。补完后 `datas_back` 也全本地（6292 键，0 远程）。

## 3. 断网验收（5 章 / 5 个不同活动，都是之前没镜像过的）

命令：`cd desktop && ./node_modules/.bin/electron.cmd . --stageprobe --offline --scene=<id> --tag=<名字>`

| 活动 · 章节 | 立绘 | 判定 | 截图 |
|---|---|---|---|
| act46side `01_beg` | `avg_199_yak_1` | **local-pixels** px=5001 | `stageprobe-act46side-final-stage.png` |
| act3d0 `01_beg` | `char_145_prove_1`, `char_166_skfire_3` | **local-pixels** | `stageprobe-act3d0-final-stage.png` |
| act14side `01_beg` | `avg_npc_222`, `avg_npc_278_1` | **local-pixels** | `stageprobe-act14side-final-stage.png` |
| act55side `01_beg` | `avg_npc_1983_1` | **local-pixels** | `stageprobe-act55side-final-stage.png` |
| act25side `01_beg` | `avg_249_mlyss_1` | **local-pixels** | `stageprobe-act25side-final-stage.png` |

每章都很干净：
- `window.__SIM_CHAR_STATS__ = {total: 13447, local: 13447, remote: 0}` —— 13k 条立绘引用**全部**走本地
- `立绘请求 N 个，失败 0 个`；`charReqs` 全是 `tstory://asset/...`，没有一条 `https://torappu.prts.wiki/.../characters/`
- 背景也是本地（`bg_forest.png` / `24_g9_manoravenue.png` / `bg_newiceforest_3.png` / `67_g1_stationruins.png` / `38_g13_trimountlivingroom.png`）
- 离线闸门 `--offline` 生效：只拦到一个 `audio/dialog/d_avg_radio.mp3`（配音资源，与立绘无关）

> act14side 前两次用 `--cue=31/40` 定位时 seek 停在 `[Dialog]` 屏障前（index 27–29），
> 改用点击推进（`--maxclicks=60`）后第 33 行就出立绘，判定通过。

## 4. 限流

**全程 429/503 命中 0 次，坏文件（57 字节占位）0 次。** 策略（`--all-chars` 默认）：

| 项 | 值 |
|---|---|
| 初始并发 | 4 |
| 恢复上限 | 6（每连续成功 50 个 +1，不是一次爬满 8） |
| 全局最小间隔 | **0.12 s**（所有 worker 共享同一个节拍器，≈8 req/s 封顶） |
| 单文件重试 | 4 次，退避 1.5 / 4 / 8 / 15 s |
| 429/503 | 并发立刻降到 1 + 冷却 45 s |
| 完整性 | PNG 必须 `%PNG` 魔数且 > 2 KB；MP3 必须 ≥ 1 KB 且带 ID3/帧同步；200 但内容不合格=失败重试，坏文件不落盘、旧坏文件会被删掉重下 |
| 断点续跑 | 已存在且校验通过直接跳过；分批 300 组，每批落 manifest + 报告 |

实测节拍器把速率压在 7.9–8.3 req/s，7 批只用了 403 s 就下完 1.79 GB，
CDN 一次都没拒绝——这比之前「8 并发硬冲」稳得多。

## 5. 离线化产物

- `web/sim/char-local.json` —— 2963 条（按 basename 去重，是**兜底**映射；
  文件名有 `6$1.png` 这种跨组重名的键会互撞，所以单靠它不够）
- `data/sim/sim-data.json` —— 重新用 `pipeline/build_sim_data.py` 生成，
  `datas_char` **13447 键全部指向本地**（`/assets/characters/...`），`datas_back` 6292 键全本地。
  这才是宿主页真正读的表，所以离线验收看的是它。

## 6. 复跑

```bash
PY=F:/commuting/envs/glm/Scripts/python.exe
$PY pipeline/fetch_assets.py --all-chars --sample 20     # 采样推算（会真下 20 组）
$PY pipeline/fetch_assets.py --all-chars --batch 300     # 全量（断点续跑）
$PY pipeline/fetch_assets.py --all-chars --dry-run       # 只列缺哪些
$PY pipeline/fetch_assets.py --old-cg                    # 补 media.prts.wiki 上的老 CG
$PY pipeline/build_sim_data.py --out data/sim/sim-data.json
$PY desktop/tools/build_sim_host.py                      # 重建 web/sim（含 char-local.json）
```

限流参数可调：`--workers 4 --max-workers 6 --min-interval 0.12 --cooldown 45`。
