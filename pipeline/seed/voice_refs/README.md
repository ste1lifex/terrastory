# voice_refs —— 旁白 / NPC 池的固定参考音色（首启从这里下载）

这三个音色**不是**干员语音（那批由 `pipeline/fetch_voices.py` 从 PRTS 的
`voice_cn` 下载），而是终末地（Arknights: Endfield）的中文语音切片：

| 文件 | 用途 | 角色 |
|---|---|---|
| `_npc.wav` | 旁白 / 无说话人台词 | 佩丽卡（Perlica） |
| `end_admin_f.wav` | 女性 / 无线索 NPC 池 | 女管理员（CV 木雅瑞林） |
| `end_admin_m.wav` | 男性线索 NPC 池 | 男管理员（CV 杨超然） |

每个 wav 旁边是配音用的参考文本 `.txt`（GLM-TTS 的 prompt 文本，必须存在）。

## 为什么放在仓库里

发布包按约定不带 `data/`、也不允许带任何音频（`pack/build_pack.py` 的
`purge_user_content()` 会删掉）。但这三个音色是配音功能的**必需参考音频**，
没有它们新装用户只能落到「随便找个干员声音」的兜底。所以把切好的成品放在
公共仓的固定路径，首启时由 `pipeline/fetch_reserved_voices.py` 下载到
`data/voices/`，和角色表 / 演出剧本一样走 GitHub raw + 两个镜像。

## 来源

`provenance.json` 记录了剪辑来源：B 站公开的终末地中文语音集（BV 号、
起始秒、时长、原始文本）。三个 wav 都是 **24 kHz 单声道 PCM16、峰值归一化
到 0.7**，由 `pipeline/fetch_endfield_voices.py` 切出；`_npc`（佩丽卡）是更早
人工切选的同系列片段。

重新生成：

```bash
python pipeline/fetch_endfield_voices.py --only end_admin_f,end_admin_m
```

## 版权

语音内容的权利归鹰角网络及相关权利人（见仓库根 `NOTICE`）。这里只放
产品运行必需的极短参考片段（合计约 550 KB），不是可再分发的素材库。
