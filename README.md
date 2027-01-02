<div align="center">

<h1><img src="host/phanesdb.svg" alt="PhanesDB" width="42" height="42" align="absmiddle" />&nbsp;&nbsp;PhanesDB</h1>

**去容器化直接排布的深色无边界沉浸式画廊与多站点媒体库工作台（Windows 10）**

[![Platform](https://img.shields.io/badge/Platform-Windows%2010-0078D4?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/Python-3.14%20Async-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Frontend](https://img.shields.io/badge/UI-Vue%203%20%2B%20TypeScript-4FC08D?logo=vuedotjs&logoColor=white)](https://vuejs.org/)
[![Host](https://img.shields.io/badge/Host-C%23%20WebView2%20%2B%20DWM-512BD4?logo=dotnet&logoColor=white)](https://developer.microsoft.com/microsoft-edge/webview2/)
[![Code by Gemini](https://img.shields.io/badge/Code-100%25%20Written%20by%20Gemini-8E75B2?logo=googlegemini&logoColor=white)](https://deepmind.google/technologies/gemini/)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)

</div>

> [!NOTE]
> **AI 编码声明**：本项目全部代码（包括 Python 异步后端、Vue 3 + TypeScript 前端、C# 原生桌面宿主、多站点插件系统及工程工具链）均**完全使用 Gemini 编写**。

---

## 简介

**PhanesDB** 是一款面向 **Windows 10**（实际开发、运行与测试均基于 Windows 10）打造的本地多站点媒体库管理与异步爬虫工作台。主线 UI 聚焦于**去容器化直接排布的深色无边界沉浸式画廊风格（Spatial）**（保留 Classic 经典工作台作为可选兼容模式）。项目采用 **Python 3.14 Async 后端 + SQLite WAL/FTS5 分库引擎 + Vue 3/TypeScript 前端 + C# DWM/WebView2 原生宿主**四端协作架构，致力于在海量图片、图集、动图与音视频规模下提供流畅的浏览、检索、本地 AI 标注与多源收藏同步体验。

---

## 界面预览

> 点击任意预览图可查看高清原图。

### 主页（沉浸式画廊）
去容器化深色无边界画廊主界面，搭配自定义动态壁纸与底部悬浮全局检索栏。

![主页](预览/主页.png)

### 浏览与管理

| 分组导航 | 创作者图库 |
| :---: | :---: |
| ![分组](预览/分组.png)<br><sub>左侧悬浮抽屉按站点与本地文件夹分组展示创作者列表，支持快速定位切换。</sub> | ![图库](预览/图库.png)<br><sub>按创作者聚合的无边界图库总览，支持跨站点筛选、排序与右侧刻度尺跳转。</sub> |

| 文件夹瀑布流 | 图片浏览页 |
| :---: | :---: |
| ![文件夹](预览/文件夹.png)<br><sub>单画师/目录高密度瀑布流浏览，配备底部时间轴与顶部快捷筛选工具栏。</sub> | ![图片浏览页](预览/图片浏览页.png)<br><sub>沉浸式大图查看器，支持原图缩放，并同时呈现原站标签与本地 AI 分类标签。</sub> |

| 漫画视图（作品信息） | 漫画视图（条漫阅读） |
| :---: | :---: |
| ![漫画视图](预览/漫画视图.png)<br><sub>图集与漫画详情页展示简介、分级、多维标签与统计信息，支持一键进入条漫模式。</sub> | ![漫画视图2](预览/漫画视图2.png)<br><sub>竖向连续条漫阅读视图，配合右侧页码刻度尺流畅翻阅长篇多页作品。</sub> |

### AI 检索、本地标注与同步设置

| 自然语言搜图（风格组合） | 自然语言搜图（角色定位） |
| :---: | :---: |
| ![自然语言搜图](预览/自然语言搜图.png)<br><sub>AI 自然语言搜图将中文描述自动拆解为标签逻辑表达式，毫秒级召回目标作品。</sub> | ![自然语言搜图2](预览/自然语言搜图2.png)<br><sub>支持直接输入中文角色名或画面意象，结合本地标签库跨站点精准找图。</sub> |

| 本地自动标注标签 | 远端站点图片同步 |
| :---: | :---: |
| ![本地自动标注标签](预览/本地自动标注标签.png)<br><sub>基于 ONNX（DirectML/CUDA/CPU）的本地 AI 标注控制台，支持 FP16 加速与防卡顿档位调节。</sub> | ![远端站点图片同步](预览/远端站点图片同步.png)<br><sub>多站点异步爬虫监控面板，支持增量/遍历同步、文件去重复用与实时日志流。</sub> |

| 青少年模式与通用设置 |
| :---: |
| ![青少年模式](预览/青少年模式.png)<br><sub>内置青少年模式与细粒度分级过滤（全年龄 / R15 / R18 / R18G），并支持切换沉浸空间与经典工作台布局。</sub> |

---

## 核心特性

### 桌面体验与双壳 UI
- **Windows 原生无边框桌面宿主**：基于 C# WebView2 + DWM 无边框宿主，支持系统托盘常驻、窗口状态记忆、开机静默自启动与单后端多窗口隔离。
- **主线沉浸式画廊 UI（Spatial）**：当前主力迭代方向为**去容器化、直接排布的深色无边界沉浸式画廊风格**，以纯透明底与内容优先排布突出作品本身；旧版 Classic 经典工作台（Fluent 风格）仅作可选兼容布局保留，支持锁定最大化与自动隐藏任务栏热区兼容。
- **动态主题与壁纸系统**：采用 `dark` / `light` / `system` 三态主题体系，支持种子色实时派生、多窗口主题同步与动态壁纸（隐藏或切后台自动暂停）。

### 多源分库与统一检索
- **站点分库 + 本地源**：各站点插件独立维护 SQLite（WAL + FTS5）分库，并内置本地文件夹源（`local`），通过 `(source, id)` 联邦寻址避免跨源冲突。
- **全文检索与自然语言增强**：支持标签中英双向扩词、作品 ID/标题/正文检索、分级过滤（`rating:`）、人脸检索（`has:face`）以及多话系列折叠与展平阅读。
- **30 天软删除回收站**：支持零拷贝软删除、按需恢复与到期自动清理。

### 本地 AI 自动标注（零 PyTorch）
- **隔离推理子进程**：基于 ONNX Runtime（默认 Windows DirectML 通用 GPU 加速，亦支持 CUDA / CPU），集成 WD14 标签预测、分级评估与可选 SCRFD 人脸检测。
- **低扰动调度**：采用批间 pacing、CPU 预取与微事务落盘，避免抢占桌面显卡与界面渲染；调整展示阈值无需重跑 GPU，异步刷新 FTS5 索引即可生效。

### 极致性能与工程保障
- **冷启动零重 I/O**：`/api/bootstrap` 快照秒返，首屏后错峰后台预热与目录对账。
- **缩略图与 206 流式直出**：WebP 缩略图缓存支持 LRU 淘汰与零 `stat` 热路径命中；视频与音频严格采用 HTTP `206 Partial Content` 分块流式传输。
- **单向分层与架构门禁**：内置自动化索引生成与 8 项架构门禁检查，保障大仓库演进过程中的模块化边界。

---

## 插件与数据源支持

PhanesDB 通过插件子进程协议（`manifest.json` + `core_hooks.py` + `@@EVENT@@`）扩展站点能力，并与内置本地文件夹源统一管理：

| 数据源 / 插件 | 扫描模式 | 文件夹即作品 | 在线取消收藏 | 收藏夹移动 | 特色能力 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`local`（内置）** | 本地目录源 | - | - | - | 纳管本地任意媒体目录，自动排除插件占用路径，移除仅清库不删盘 |
| **`twitter`** | `standard` | - | ✅ | - | Cookie 同步与在线校验、单目标/列表增量抓取 |
| **`pixiv`** | `flat` | - | ✅ | - | 画师 UID 列表管理、登录态校验与在线取藏 |
| **`douyin`** | `standard` | - | ✅ | ✅ | 收藏夹同步、伴生音频支持、CDP 收藏夹获取与级联取藏 |
| **`ehentai`** | `two_level_gallery` | ✅ | ✅ | ✅ | 双层图集管理、收藏夹分类排序与跨目录迁移 |
| **`jmcomic`** | `nested_gallery` | ✅ | ✅ | ✅ | 嵌套图集/多话支持、收藏同步与跨目录迁移 |
| **`hunter`** | `standard` | - | - | - | Danbooru 生态发现与独立子导航工作流 |

---

## 系统架构

```mermaid
flowchart LR
    Boot["PhanesDB.exe / app_host.py<br/>单后端多窗探测"] --> Host
    Boot --> Srv
    Host["C# 宿主 (host/)<br/>DWM Acrylic + WebView2"] <--> UI["Vue 3 + TS 前端 (ui/)<br/>Spatial / Classic 双壳 UI"]
    UI <-->|"HTTP/1.1 + 206 + WS"| Srv["Python 3.14 Async 后端 (core/server/)"]
    Srv <--> Hub["MultiSourceDatabaseHub (core/db/)<br/>多库 SQLite WAL + FTS5"]
    Srv <--> Thumbs["ThumbnailService (core/thumbs/)<br/>WebP 缓存 + LRU 淘汰"]
    Srv <--> Tagger["Local AI Tagger (core/tagger/)<br/>ONNX 隔离推理子进程"]
    Srv <--> PM["PluginManager (core/plugin_manager/)"]
    PM <-->|"JSONL / @@EVENT@@"| Sub["插件子进程 (plugins/*/)"]
    Srv <--> CDPHub["CDPHub (core/cdp_hub/)<br/>按需懒建连浏览器复用代理"]
```

### 技术栈

| 层级 | 技术选型 |
| :--- | :--- |
| **桌面宿主** | C#（.NET Framework `csc.exe` 零重型 IDE 依赖编译）、Windows DWM API、WebView2 |
| **前端界面** | Vue 3.5、TypeScript 5.7、Vite 6、CSS `color-mix()` 主题派生、Rive Canvas |
| **核心后端** | Python 3.14 Async、`websockets`、`httpx[http2,socks]`、`Pillow` |
| **数据存储** | SQLite（WAL 模式 + FTS5 全文检索）、分库隔离与原子落盘 |
| **本地 AI** | `onnxruntime-directml`（可选 `onnxruntime-gpu` / `onnxruntime`）、`numpy` |

---

## 目录结构

```text
PhanesDB/
├── app_host.py             # Python 核心启动与桌面宿主调度入口
├── 启动器.pyw               # 兼容启动入口（自动引导 .venv 与环境检查）
├── requirements.txt        # Python 核心与本地 AI 运行依赖
├── core/                   # 后端核心：HTTP/WS 服务、路由、分库 DB、缩略图、AI 标注、插件管理、CDP Hub
├── ui/                     # Vue 3 + TypeScript 前端工程与主题引擎
├── host/                   # Windows 原生 C# WebView2 宿主与启动器源码
├── plugins/                # 多站点爬虫插件（twitter / pixiv / douyin / ehentai / jmcomic / hunter）
├── tools/                  # 引导安装、C# 宿主编译、数据库迁移、代码索引与架构门禁工具
├── tests/                  # 后端单元测试与故障注入测试
└── docs/                   # 架构神经图、跨端契约文档与开发指南
```

---

## 快速开始

### 环境要求
- **操作系统**：Windows 10（实际开发、运行与测试环境）
- **Python**：Python 3.14+（项目通过独立 `.venv` 隔离依赖）
- **Node.js**：Node.js 20+（仅前端开发与构建需要）
- **WebView2 Runtime**：需已安装 Microsoft Edge WebView2 Runtime（Windows 10 通常已随 Edge 内置，缺失时可单独安装）

### 1. 获取源码与初始化环境

```powershell
git clone https://github.com/Vkriee/PhanesDB.git
cd PhanesDB
```

**方式 A：一键引导启动（推荐）**  
直接运行 `启动器.pyw` 或通过 `tools/bootstrap.py` 自动创建 `.venv`、安装 `requirements.txt` 依赖并检查产物：

```powershell
python tools\bootstrap.py --launch-after
```

**方式 B：手动初始化 `.venv`**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> [!TIP]
> 方式 A（`tools/bootstrap.py`）会识别 `requirements.txt` 中的 `# no-deps` 标记，以 `--no-deps` 安装 `onnxruntime-directml`（跳过 `sympy`、`mpmath`、`protobuf`、`packaging`、`flatbuffers` 等约 78 MB 的离线工具依赖）。手动执行方式 B 时若也想保持精简，可先装其余依赖再用 `--no-deps` 安装 `onnxruntime-directml>=1.19.0`。

> [!TIP]
> 默认安装 `onnxruntime-directml` 以支持各类 Windows GPU 通用加速；如需切换为 NVIDIA CUDA 12 或纯 CPU，可在 `.venv` 中卸载 `onnxruntime-directml` 后改安装 `onnxruntime-gpu>=1.19.0` 或 `onnxruntime>=1.19.0`。

### 2. 构建前端与桌面宿主

```powershell
# 构建前端产物 (ui/dist)
Push-Location ui
npm.cmd install
npm.cmd run build
Pop-Location

# 生成主题默认常量并编译 C# 原生宿主
.\.venv\Scripts\python.exe tools\gen_host_theme_defaults.py
.\.venv\Scripts\python.exe tools\host_compiler.py
```

### 3. 启动应用

```powershell
# 标准桌面模式启动
.\.venv\Scripts\python.exe app_host.py

# 仅启动本地 HTTP + WebSocket 服务（用于浏览器联调或离线测试）
.\.venv\Scripts\python.exe app_host.py --server-only

# 静默启动至系统托盘并后台预热
.\.venv\Scripts\python.exe app_host.py --silent
```

---

## 开发与验证

项目在 PowerShell 5.1 环境下提供完整的自动化测试与架构门禁命令：

```powershell
# 1. 运行后端单元测试
.\.venv\Scripts\python.exe -m unittest discover -s tests

# 2. 前端类型检查、单元测试与构建
Push-Location ui; npm.cmd run typecheck; npm.cmd run test:theme; npm.cmd run test:strip; npm.cmd run build; Pop-Location

# 3. 更新代码索引并运行 8 项架构门禁（分层、循环依赖、硬编码色、站点解耦等）
.\.venv\Scripts\python.exe tools\gen_code_map.py; .\.venv\Scripts\python.exe tools\lint_arch.py
```

---

## 文档索引

项目采用契约驱动架构，详细设计与协议规范请查阅：

- [系统架构神经图](docs/architecture.md)：四端协作拓扑、模块合法依赖方向、核心状态真相源与性能不变量
- [模块协作契约索引](docs/contracts/README.md)：
  - [前后端接口契约](docs/contracts/frontend-backend-api.md)（REST / WS / 搜索语法）
  - [插件协议契约](docs/contracts/plugin-protocol.md)（Manifest / Schema / `@@EVENT@@`）
  - [C# 宿主与多窗口 IPC 契约](docs/contracts/host-multiwindow-ipc.md)
  - [存储、配置与媒体命名契约](docs/contracts/storage-config-media.md)
- [UI 设计指南](docs/guides/ui-design.md) / [后端避坑指南](docs/guides/backend-pitfalls.md) / [模块化治理指南](docs/guides/modularization.md)

---

## 免责声明

本项目仅供个人本地媒体资料整理、学习与技术研究使用。请严格遵守各目标站点的服务条款、版权规定及当地法律法规，切勿将本项目用于任何违反法律法规或侵犯他人合法权益的用途；因使用本项目产生的任何风险与后果均由使用者自行承担。

---

## 开源协议

本项目基于 **GNU General Public License v3.0 (GPLv3)** 协议开源。详情请参阅 [GPL-3.0 协议全文](https://www.gnu.org/licenses/gpl-3.0.html)（如需随仓分发，建议同时在仓库根目录补充 `LICENSE` 文件）。
