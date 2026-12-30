# Windows 轻量版和配音组件

## v0.2.2 主程序与 v0.2.1 配音环境

普通用户下载 `terrastory-portable-lite-v0.2.2.zip` 即可。程序从随包的 [engine-glm.json](../terrastory/engine-glm.json) 读取可选环境的版本、文件名、下载地址、大小和 SHA-256。以下三个附件保留在 [v0.2.1](https://github.com/ste1lifex/terrastory/releases/tag/v0.2.1)。v0.2.2 只发布主程序和校验文件。

- `terrastory-glm-win-x64-v0.2.1.zip.001`
- `terrastory-glm-win-x64-v0.2.1.zip.002`
- `terrastory-glm-win-x64-v0.2.1.zip.003`

需要离线导入时，可将这三个分片放在 `_pack/engine-glm-v0.2.1/`，运行 `python pack/merge_engine.py`。脚本会核对校验值，在同一目录生成可直接导入的完整环境 ZIP。

应用版本升级时，依赖没有变化即可保留此清单和原来的 Release 下载地址。无需再次打包、上传或下载配音环境。

环境分片与应用中的清单必须逐字节对应。更换分片后需要同步清单并重建主包。发布前核对分片的大小和摘要。发布后用空白目录验证程序能直接从 Release 下载分片，再验证取消、继续安装和卸载。模型与参考音色由各自的下载器获取，无需打入 Release。

## 在 Windows 上构建

只改阅读端时可复用仓库里的清单和它指向的环境。新建环境需要准备带 GLM 依赖的 Python 3.12 x64 开发环境，确认 `build_pack.py` 中的 `DEV_SITE_PACKAGES` 指向该环境，再执行以下操作。

```powershell
$version = (Get-Content -Raw VERSION).Trim()
python pack/build_engine.py
Copy-Item -LiteralPath "_pack/engine-glm-v$version/engine-glm.json" -Destination terrastory/engine-glm.json
python pack/build_pack.py --edition lite
```

已存在的同版本环境不会被构建脚本覆盖。脚本只打包单独的 Python 解释器、原生库与配音依赖。轻量包保留本地服务、阅读与演出、下载器和音频处理所需依赖。使用 `--out` 可为轻量包指定单独的构建目录。

## 安装和恢复

便携版把配音环境装在 `engines/glm/`，模型放在 `_extra/glm/`，音色在 `app/data/voices/`。安装时先在 `engines/downloads/` 写入可续传文件，依次校验每个分片，再解压到临时目录。检查文件数量、大小、解释器和关键依赖后切换目录。卸载只处理带有本程序安装标记的引擎目录。

离线导入环境时，将全部分片原样放在 `engines/downloads/`，打开「下载管理 → 本地 AI 配音」，点击「安装环境」。手动放入的分片会保留。模型和音色各有单独的就绪检查。

## 后续接入 MOSS-TTSD

当前只启用 GLM-TTS。接入第二个引擎时沿用 [Engine 和 Model 接口](../terrastory/engines.py)。

1. 为新引擎提供独立的环境清单、依赖列表和安装目录。当前安装器适配 Windows x64 便携 Python 3.12。使用其他解释器时也要调整路径配置和安装检查。
2. 实现模型目录、校验、已用空间和工作进程环境变量。下载脚本接受 `--home`、`--workers`、`--max-mbps`，按行输出 `PROGRESS ` 加 JSON，字段包括 `done`、`total`、`percent`、`phase` 和 `speed`。
3. 实现独立工作进程模块，兼容 [app.py](../app.py) 调用章节生成时的命令行和进度格式。让新引擎自己处理说话人、音频切分和采样率。需要不同的参考音色时再调整音色准备逻辑。
4. 把模型脚本、进程模块和清单加入轻量包文件列表，注册引擎并在验证通过后启用。切换前检查已生成音频的复用策略。
