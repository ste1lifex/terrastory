<img src="web/terrastory-icon.png" alt="泰拉故事图标" width="96" align="right">

# 泰拉故事 · TerraStory

泰拉故事是《明日方舟》的同人剧情阅读器。可以顺着故事补剧情，对照不同语言的台词，也可以搜索以前读过的章节，再回到演出里看那一段。素材准备好后，阅读、搜索和回放都能离线使用。

**[⬇ 下载便携版](https://pan.quark.cn/s/ff081ef0d2c2)** · [快速开始](#快速开始) · [功能与截图](#现状) · [开发与打包](#开发与打包) · [授权与素材来源](#授权与素材来源)

## 现状

| 功能 | 用法 |
| --- | --- |
| **剧情阅读** | 从主线、活动、干员密录、故事集等分类找章节，也能查看干员档案和模组文本。支持简体中文、繁体中文、英语、日语和韩语。有对应译文的章节可以双语对照。 |
| **演出回放** | 通过 PRTS 剧情播放器还原有素材的演出，包括立绘、背景、CG、音乐、音效和分支选项。可调速、跳到指定进度，或翻看台词记录。 |
| **台词搜索** | 搜索台词和章节标题，按分类、语言或配音状态筛选。记不清写法时，也可以用拼音、首字母或同音字提示来找。 |
| **本地配音** | 在「生成」页查看角色的音色分配、试听或手动更换，再用 GLM-TTS 逐句合成。生成中断后可以接着跑。 |

| 剧情目录 | 双语阅读 |
| --- | --- |
| ![剧情目录与筛选](docs/preview/01-catalog.jpg) | ![阅读页中的双语台词](docs/preview/02-reader.jpg) |
| **演出回放** | **台词搜索** |
| ![演出播放器与控制条](docs/preview/03-stage.jpg) | ![台词搜索结果](docs/preview/04-search.jpg) |

## 快速开始

### Windows x64 便携版

**[下载最新便携包（夸克网盘）](https://pan.quark.cn/s/ff081ef0d2c2)** — `terrastory-portable-full-v0.1.5.zip`，约 2.7 GB。
网盘里只放这一个包；GitHub 这边只有代码，不含素材与便携包。

1. 把压缩包解压到可写目录，例如 `D:\TerraStory`。整包是单个 zip，不需要合并分卷。
2. 双击 `TerraStory.exe`。便携包已带 Python 和 Electron。
3. 在「准备」页下载剧情与演出素材，再建立索引。取消下载后，已下载的文件会保留，下次可以继续。
4. 素材与索引就绪后，配音模型还没下载时可以点「先进入（配音暂不可用）」开始阅读。想生成配音时，从导航栏的「准备」补下模型。

首次准备需要联网。剧情和演出素材通常占十余 GB，配音模型另需约 8 GB。缺少演出资源的章节仍可读取已下载的正文。

### 从源码运行

需要 Python 3.12 和 Node.js 20 或更高版本。在仓库根目录运行下面的命令。

```sh
python -m pip install -r requirements.txt
npm --prefix desktop install
npm --prefix desktop start
```

桌面应用会启动本地后端，并在需要时打开「准备」页。只用阅读、演出和搜索时，可以仅安装 [`requirements.txt`](requirements.txt) 中「核心」一节的依赖。

也可以通过命令行准备素材。第一条只检查本地缺项和磁盘空间，第二条开始下载并建索引。

```sh
python pipeline/bootstrap.py --check
python pipeline/bootstrap.py
```

### 使用中的几个问题

- **目录是空的或搜不到新章节。** 在「准备」页查看素材和索引状态。素材齐了以后，可以点「建立索引」。源码版也可以运行 `python pipeline/bootstrap.py --only indexes`。
- **有正文，演出里却缺图或缺声音。** 章节正文和演出资源是分开下载的。可以在「准备」页检查素材，或切回阅读模式继续读。
- **想保留已下载的素材和配音。** 源码版的数据在 `data/`，便携版在 `app/data/`。目录里包含剧情、索引和生成的配音，迁移时可以一起保留。

## 开发与打包

| 路径 | 用途 |
| --- | --- |
| [`desktop/`](desktop/) | Electron 主进程、窗口、资源协议和本地后端启动 |
| [`web/`](web/) | 剧情目录、阅读、演出、搜索与生成页面，由 FastAPI 直接托管 |
| [`app.py`](app.py) 和 [`terrastory/`](terrastory/) | API、剧情库、搜索、素材准备和配音 |
| [`pipeline/`](pipeline/) | 下载素材，生成索引与缩略图 |
| [`pack/`](pack/) 和 [`tests/`](tests/) | Windows 便携包构建与自动化验收 |

### 在浏览器里调试

在仓库根目录运行 `python -m uvicorn app:app --port 7861`，然后打开 [http://127.0.0.1:7861/](http://127.0.0.1:7861/)。需要验证 Electron 窗口或桌面资源路径时，使用 `npm --prefix desktop start`。

### 跑测试与构建便携包

```sh
npm install
python tests/run_all.py
```

测试覆盖 API、静态检查和真实浏览器页面。页面改动可以单独跑 `python tests/run_all.py --only ui`，需要本机有 Chrome 或 Edge，推荐用 Node.js 24 跑浏览器测试。

在 Windows 上装好源码依赖后，可以用 PowerShell 构建便携包。`--site-packages` 指向当前 Python 环境的依赖目录。构建目录和压缩包都输出到 `_pack/`。

```powershell
$sitePackages = python -c "import sysconfig; print(sysconfig.get_path('purelib'))"
python pack/build_pack.py --edition full --site-packages "$sitePackages"
```

环境约定和验收步骤见 [AGENTS.md](AGENTS.md) 与 [测试说明](tests/README.md)。如果要报告问题，请附上版本、启动方式和复现步骤。演出或配音的问题也请带上章节名。

## 授权与素材来源

泰拉故事是独立的同人项目。项目自有代码、文档和图标采用 [CC BY-NC-SA 4.0](LICENSE)。剧情、立绘、音乐和角色语音按需准备到本地，游戏内容的权利归鹰角网络及相关权利人。PRTS 引擎、字体、其他第三方组件与截图的具体来源见 [NOTICE](NOTICE)。
