# PhanesDB 模块协作契约索引

> **适用版本**：PhanesDB v2（Python 3.14 Async + SQLite WAL/FTS5 + Vue 3 + Windows 10 WebView2）  
> **契约目录**：`docs/contracts/`  
> **架构总览**：[docs/architecture.md](../architecture.md)  
> **定位**：本文档集定义前后端、Cats 爬虫插件、Windows 原生宿主与持久化存储之间的**正式协作边界**，作为跨模块开发、联调与回归测试的唯一接口基准。

---

## 一、契约文件清单

| 契约文件 | 覆盖边界 | 核心对应源码 |
| :--- | :--- | :--- |
| [frontend-backend-api.md](./frontend-backend-api.md) | **前后端接口契约**：REST HTTP/1.1 API、冷启动快照、检索表达式语法、WebSocket 实时推送协议 | `core/server/`, `core/routes/`, `ui/src/api.ts`, `ui/src/types.ts`, `ui/src/App.vue`, `ui/src/composables/` |
| [plugin-protocol.md](./plugin-protocol.md) | **插件协议契约**：`manifest.json`、`config_schema.json`、子进程命令行、`stdin`/`stdout @@EVENT@@` 双向通信、公共 SDK | `core/plugin_manager/`, `core/ratelimit.py`, `core/plugin_sdk.py`, `core/cookie_sync/`, `core/creeper/`, `plugins/*/` |
| [host-multiwindow-ipc.md](./host-multiwindow-ipc.md) | **C# 宿主 / 启动参数 / 多窗口通信契约**：`app_host.py`、`PhanesDBHost.cs`、单后端多窗口发现、`stdin`/`stdout` 显隐控制、`PostWebMessage`、自启动注册表 | `app_host.py`, `启动器.pyw`, `host/PhanesDBLauncher.cs`, `host/PhanesDBHost.cs`, `core/autostart.py` |
| [storage-config-media.md](./storage-config-media.md) | **数据库表结构 / JSON 配置 / 媒体命名契约**：分库隔离 SQLite + FTS5 Schema、`data/*.json`、插件配置归一化、本地目录与文件名规则 | `core/db/`, `core/default_app_settings.json`, `core/app_config.py`, `core/tag_dict.py`, `core/thumbs/`, `plugins/*/spider.py` |

---

## 二、模块职责与归属矩阵

| 模块层 | 职责边界 | 禁止越界行为 |
| :--- | :--- | :--- |
| **Vue 3 前端 (`ui/`)** | 以 **Spatial 去容器化深色无边界沉浸式画廊**为主线 UI（保留 Classic Fluent 工作台兼容分支），承载全站视图与 `DetailView` 大图覆盖层、维护内存级滚动/图库分页/侧键导航栈、响应 WebSocket 增量同步 | 严禁直接访问磁盘文件或 SQLite；严禁将爬虫配置混入全局 `SettingsView` |
| **Python 核心后端 (`core/`)** | HTTP/WS 服务、多库联邦路由、WebP 缩略图与 206 Range 流式传输、插件子进程调度、冷启动快照与后台预热 | 严禁写死单一站点逻辑；非用户主动操作严禁经 `CDPHub` 或直连发起 `127.0.0.1:9222` WebSocket 握手 |
| **Cats 爬虫插件 (`plugins/*/`)** | 站点抓取、反爬/限流退避、原文件落盘、通过 `@@EVENT@@` 上报元数据与词典 | 严禁直接读写核心全局 `app_settings.json` 或其他插件的 `.db` 文件 |
| **C# 原生宿主 (`host/`)** | 无边框 DWM 圆角窗体、自动隐藏任务栏热区、WebView2 容器、托盘托管、静默预热与唤醒 | 严禁自建本地数据库或重复启动第二个 Python 后端 |

---

## 三、跨模块全局不变量（Invariants）

> 7 条跨模块全局硬红线（多库联合寻址、单向分层、零站点硬编码/字面量色/裸拷贝、回环直连与敏感脱敏、原子落盘与迁移备份、热路径非阻塞、增量模块化与存量隔离）以 [`.agents/rules/AGENTS.md`](../../.agents/rules/AGENTS.md) 为唯一权威定义；此处仅补充与契约直接相关的执行细节：

1. **多库 `source` 枚举范围**：各站点插件独立自增主键 `id` 均从 `1` 开始，跨模块传递 `creator_id` / `work_id` 时必带 `source`（`twitter` / `pixiv` / `ehentai` / `douyin` / `hunter` / `jmcomic`）。
2. **Chrome 调试零打扰**：日常端口状态检测仅允许被动读取 HTTP `/json/version` 或 `DevToolsActivePort` + TCP 连通性测试；仅在用户主动启动依赖 Chrome 的爬虫（如 Twitter / Douyin）、点击「更新 Cookies」或「获取收藏夹分组」时，才允许经 `core/cdp_hub/` 按需懒建连发起 CDP WebSocket 握手。
3. **敏感凭据存储边界**：Cookie 与 API Key 明文仅允许保存在各自配置受保护字段（如 `auth.cookies`）中，对外 API/WS 与日志一律脱敏。
