# PhanesDB 系统神经图

> 仅沉淀跨端拓扑、状态真相源与性能不变量；单文件清单见 `docs/generated/file_index.md`，接口章节速查见 `docs/generated/contracts_toc.md` 与 `docs/contracts/`。

## 一、四端协作拓扑

```mermaid
flowchart LR
    Boot["PhanesDB.exe / app_host.py<br/>探测 runtime.json · 单后端多窗"] --> Host
    Boot --> Srv
    Host["C# 宿主 PhanesDBHost.cs<br/>DWM Acrylic + WebView2 · --lock-maximized"] <--> UI["Vue 3 ui/src/ (App.vue 薄分发)<br/>SpatialAppHost / SpatialShell (默认) · Classic Workbench · WorkActionBus"]
    UI <-->|"HTTP/1.1 + 206 + WS"| Srv["Python core/server/<br/>routes/* (含 hunter · wallpaper · local_folders)"]
    UI -.->|"SpatialWallpaperLayer<br/>/api/wallpaper/media 206 (禁查询串路径)"| Srv
    Srv <--> Hub["MultiSourceDatabaseHub (core/db/)<br/>插件分库 + 内置 data/local.db (scanner_local) · (source,id) 并发查 SQLite WAL+FTS5 · 8192 路径 LRU"]
    Srv <--> Thumbs["ThumbnailService (core/thumbs/)<br/>thumbs_cache.db + 磁盘容量 LRU 淘汰"]
    Srv <--> PM["PluginManager (core/plugin_manager/)<br/>manifest + core_hooks 惰性加载"]
    PM <-->|"STOP/RPC · @@EVENT@@"| Sub["插件子进程 plugins/*/plugin_runner.py"]
    Sub -.->|"令牌/429"| RL["core/ratelimit.py"]
    Srv <--> CDPHub["CDPHub (core/cdp_hub/)<br/>127.0.0.1:0 多路复用代理 · 懒建连保活"]
    Sub -.->|"PHANES_CDP_HUB_URL/TOKEN"| CDPHub
```

### 本地 AI 自动标注拓扑

```mermaid
flowchart LR
    FolderUI["画师文件夹工具栏 / 设置页"] -->|"POST /api/ai-tag/jobs"| JobMgr["core/tagger/job_manager.py<br/>gallery_strategy.py 自适应抽样与分级下限 · 文件夹互斥"]
    JobMgr -->|"JSONL RPC · 低优先级 pacing"| Worker["隔离推理子进程 worker_proc.py<br/>.venv ONNX (CUDA/DML/CPU)"]
    Worker -->|"微批 <30ms"| HubDB["plugins/<id>/data/<id>.db + data/local.db (v17)<br/>media_ai_state · ai_*_tags · work_ai_summary"]
    FolderUI -->|"POST /api/ai-tag/thresholds/apply"| Refresher["ThresholdFtsRefresher<br/>0 GPU 重跑 · 异步微批刷新 FTS5"]
    Refresher --> HubDB
```

### 主题派生与多窗同步拓扑

```mermaid
flowchart LR
    ThemeJSON["data/config/theme.json<br/>种子 + 覆盖差异 (.tmp/.bak)"] <-->|"GET/PUT /api/theme"| ThemeAPI["core/routes/theme.py<br/>core/theme_config.py"]
    ThemeAPI -->|"WS theme_changed(version)"| Engine["ui/src/theme/engine.ts<br/>resolveTheme / applyTheme"]
    Registry["ui/src/theme/tokenRegistry.ts<br/>presets/*.json + tokens.css"] --> Engine
    Registry -.->|"构建期生成<br/>gen_host_theme_defaults.py"| HostDef["host/ThemeDefaults.cs<br/>出厂默认常量"]
    Engine -->|":root 写种子与覆盖<br/>CSS color-mix() 浏览器实时派生"| DOM["主窗 / 详情副窗 / 插件界面"]
    Engine <-->|"首屏防闪摘要"| LSCache["localStorage<br/>ui/index.html 内联脚本"]
    ThemeJSON -.->|"冷启动 --theme-config"| HostTheme["C# 宿主 PhanesDBHost.cs<br/>窗底 / DWM 明暗 / 托盘色板"]
    HostDef --> HostTheme
    Engine -->|"host_backdrop 9 段 IPC"| HostTheme
```

### 模块分层与合法依赖方向（Allowed Dependency DAG）

> 新增文件/模块严守单向依赖，禁止跨层反向或跨包成环。阶段 C 已解除前端 `types/media.ts`、`core/routes/__init__.py` 顶层环与 `core/db/move_fs ↔ queries_detail` 共 3 组环路；剩余 1 组历史运行时环（`core.cdp_hub ↔ core.cookie_sync.cdp`）、29 处路由私有直访与 23 个 🔴 巨石已由 `tools/lint_arch.py`（`tools/lint_modularity.py`）机械棘轮冻结，按「存量冻结、增量零容忍」治理，详见 [docs/guides/modularization.md](./guides/modularization.md)。

| 端 | 层级（自上而下） | 对应路径 | 允许依赖方向 |
| :--- | :--- | :--- | :--- |
| 后端 | 入口 / 宿主 | `app_host.py`、`host/` | → `core/server/`、`tools/host_compiler.py` |
| 后端 | 服务壳层 | `core/server/`（装配、HTTP/WS 协议、生命周期） | → `core/routes/`、领域服务层、底座层 |
| 后端 | 接口层 | `core/routes/`（含 `video_sidecars.py`、`work_metrics.py` 参数校验与响应编排） | → 领域服务层公开方法 / `core/db/` 公开方法（禁写裸 SQL 或新增 `db._*`/`srv._*` 直访） |
| 后端 | 领域服务层 | `core/plugin_manager/`、`core/tagger/`、`core/series/`、`core/nl_search/`、`core/thumbs/`、`core/cookie_sync/`、`core/cdp_hub/`、`core/llm/`、`core/updater.py` | → 数据与基础底座层（插件协议调用仅限 `core/plugin_manager/hook_loader.py`） |
| 后端 | 数据与基础底座 | `core/db/`（含 `sidecars.py`）、`core/app_config.py`、`core/theme_config.py`、`core/tag_dict.py`、`core/media_probe.py`、`core/ratelimit.py`、`core/creeper/`、`core/plugin_sdk.py`（仅插件侧与原子原语） | 同层最小依赖，严禁反向依赖上层 |
| 后端 | 插件隔离层 | `plugins/<id>/`（含 `plugins/bilibili/`） | 仅允许 `plugins → core`（`hunter` 为现存一等子系统特例） |
| 前端 | 视图 / 组件 | `ui/src/App.vue`（双壳薄分发：主线默认 `SpatialAppHost`/`SpatialShell` 去容器化深色无边界沉浸式画廊；Classic Fluent 工作台按需兼容分支）、`ui/src/components/`（含 `spatial/`、`detail/longvideo/`、`SpatialWallpaperLayer.vue`） | → `composables/`、`api.ts`、`api/`、`utils/`、`theme/`、`types/` |
| 前端 | 状态与编排 | `ui/src/composables/`（含 `detail/` 长视频弹幕/字幕/续播引擎） | → `api.ts`、`api/`、`utils/`、`theme/`、`types/` |
| 前端 | 接口层 | `ui/src/api.ts`、`ui/src/api/`（如 `wallpaper.ts`、`videoSidecars.ts`） | → `utils/`、`types/` |
| 前端 | 纯工具与主题 | `ui/src/utils/`、`ui/src/theme/` | → `types/` |
| 前端 | 纯类型层 | `ui/src/types.ts`、`ui/src/types/` | 零向上依赖（仅可互引 `types/`） |

## 二、核心状态真相源表（Source of Truth Map）

| 状态域 | 唯一真相源 | 写入入口 | 跨视图 / 跨端同步 |
| :--- | :--- | :--- | :--- |
| 收藏 (`is_favorite`) | 各插件库 `works.is_favorite` | `useWorkActions.onToggleFavorite` → `routes/library.py` | `syncFavoriteAcrossMemory` + WS `favorite_toggled` |
| 文件夹角色与能力 | `plugins/<id>/core_hooks.py:resolve_folder_role` | `routes/work_actions.py` 随 `creator`/`workDetail` 下发 | `WorkContextMenu` 自洽解析（`folderHints` 首帧加速） |
| 作品高频动作（删/拉黑/取藏/移） | 插件库 `works`/`work_blacklist` + 磁盘媒体 | `useWorkActions.ts` 经 `WorkActionBus` | `removeWorkFromDetail` + `refreshOverview()` → `refreshTick++`；WS `work_deleted`/`work_online_updated`/`work_moved` |
| 回收站（30 天软删除） | 各插件库 `trash_items` / `trash_folders`（0 拷贝，文件夹同盘隔离至 `.phanes_trash/`） | `routes/trash.py` + `routes/trash_folders.py` + `db/trash_ops.py` + `db/trash_folder_ops.py` | WS `trash_updated`；到期由 `routes/trash.py`（及 `trash_folders.py`）清理 |
| 主题配色（种子 + 覆写） | `data/config/theme.json`（三态预设 `dark` / `light` / `system`）+ `ui/src/theme/tokenRegistry.ts` | `core/routes/theme.py` + `core/theme_config.py` + `useThemeAppearance.ts` | WS `theme_changed`（带 `version`）+ `localStorage` 首屏防闪缓存 + `engine.ts` 应用至 `:root` + `host_backdrop` 9 段 IPC 与 `--theme-config` 冷启动同步 C# 宿主（出厂兜底由 `gen_host_theme_defaults.py` 生成 `host/ThemeDefaults.cs`） |
| 双 UI 布局与锁定最大化 | `data/app_settings.json`（`preferences.ui_layout`，默认 `"spatial"`） | `routes/system.py` + `useAppShellState.ts` | WS `preferences_updated` + `PhanesDBHost.cs`（冷启动 `--lock-maximized` / 运行时 IPC `lock_maximized:0\|1`，保留自动隐藏任务栏 2px 热区且不覆写 `data/window_bounds.json`） |
| 内置动态壁纸 | `data/app_settings.json`（`preferences.wallpaper`） | `routes/system.py` + `routes/wallpaper.py`（`/api/wallpaper/media` 206 流式直出，禁查询串路径；`/api/system/pick-file` 非阻塞选文件）+ `useAppShellState.onUpdateWallpaper` | WS `preferences_updated` + `SpatialWallpaperLayer`（`window_hidden` 托盘隐藏/失焦自动暂停，`window_visible` 恢复） |
| 动态材质、字体缩放与偏好 | `data/app_settings.json` | `routes/system.py` + `useThemeAppearance.ts` | `webview.postMessage` → `PhanesDBHost.cs` + WS `preferences_updated` |
| 插件配置与登录态 | `plugins/<id>/config.json`（脱敏回显） | `routes/plugins.py` + `cookie_ops.py` | `normalize_config` Hook + WS `plugin_updated` |
| 浏览器 CDP 复用连接 | `PhanesDBCoreServer.cdp_hub` 内存态 | `core/cdp_hub/`（懒建连）+ `POST /api/plugins/cdp-disconnect` | WS `cdp_hub_status`（仅 CATS 插件管理页展示与手动断开） |
| 首屏快照与后端坐标 | `data/bootstrap_snapshot.json`、`data/runtime.json` | `server/prewarm.py`、`app_host.py` | `/api/bootstrap` 秒返后推 WS `overview_snapshot` |
| 多话系列（跨图集折叠/展平） | 各插件库 `work_series` / `work_series_items` / `work_series_exclusions`（Schema v10） | `core/routes/series.py` + `core/db/series_ops.py`；AI 关联由 `core/series/`（`bucketer` 粗分桶 → `llm_linker` 严格校验 → `job_manager` 异步任务）经 `core/llm/client.py`（复用 `plugins_global.llm`，回环直连）执行 | WS `series_autolink_*` / `series_updated`；前端 `activeWorkSeriesId` + `useWorkFolderLoader`/`useDetailChapters` 展平阅读 |
| 内置本地文件夹源 (`local`) | `data/local.db`（Schema v15，规范化绝对路径）+ `data/app_settings.json`（`local_library`） | `core/routes/local_folders.py` + `core/db/scanner_local.py`（自动发现排除插件占用目录，移除仅清库不删盘） | `/api/bootstrap` & `/api/overview` 下发 `source_meta` + WS `library_updated(plugin_id="local")` |
| AI 标签与分级元数据 | 各插件库及 `data/local.db` 的 `media_ai_state`（含 `wd_error`/`wd_error_at` 部分索引） / `ai_work_tags` / `ai_media_tags` / `work_ai_summary`（Schema v17，零污染原站 `work_tags`） | `core/tagger/pipeline.py` + `core/tagger/gallery_strategy.py`（自适应抽样、图集全量标签聚合、三层 R18 规则与 `manifest.rating_hints` 分级下限）+ `core/db/ai_tag_ops.py` + `core/db/ai_tag_failures.py` + `core/routes/ai_tagger.py` + `core/routes/ai_tagger_library.py` | WS 节流 `ai_tag_progress`/`ai_tag_done`/`work_tags_updated`；存宽落库、按活跃阈值读滤（0 GPU 重跑）；失败作品经 `GET /api/ai-tag/library-failed` 呈现于 `AiFailedWorksStrip.vue` |
| AI 标注配置与推理依赖 | `data/app_settings.json` (`ai_tagging`，含 `hardware_backend`)、`data/ai_runtime_state.json` | `core/routes/ai_tagger.py` + `core/routes/ai_tagger_deps.py` + `core/tagger/runtime_env.py`（纯元数据探测）+ `core/tagger/deps_installer.py`（按需下载/切换/卸载）+ `core/tagger/threshold_refresh.py` | WS `ai_model_download_progress` / `ai_deps_install_progress` / `ai_thresholds_fts_progress` / `ai_tagging_updated` |
| 数据迁移备份 | `data/migration_backups/<时间戳>_<名>/`（`manifest.json` 含 `update_version`/`update_id`） | `tools/migrations/runner.py:create_migration_backup` + `core/routes/system.py`（`/api/backups*`） | 按更新批次聚合展示、支持单个删除与一键清理；健康运行满 7 天后由维护管线自动清理 |
| 视频伴随资产与目录标记 | `{creator_folder}/.sidecars/{work_id}/` + `.phanes_folder.json` + `works.extra_metadata_json`（复用 Schema v17） | `core/db/sidecars.py` + `core/routes/video_sidecars.py` + `core/db/scanner_standard.py` | `/api/thumb/{id}/0` 优先封面（缺失降级视频帧并返回 `no-store`）；详情页经 `api/videoSidecars.ts` 按 `(work_id, media_index, source)` 懒拉弹幕/字幕/评论，跨夹迁移/删除自动隔离 |
| 长视频偏好与播放续播 | `data/app_settings.json` (`preferences.long_video`) + `localStorage` (`phanes_video_progress_v1`, LRU 上限 300) | `core/routes/system.py` + `ui/src/components/detail/longvideo/LongVideoPlayer.vue` + `useVideoProgressStore.ts` | WS `preferences_updated` 跨窗同步长视频与弹幕/字幕偏好；单机断点续播本地防抖落盘 |

## 三、关键性能与生命周期不变量

1. **冷启动零重 I/O**：前 15s 禁全表扫描/同步 `stat`；`/api/bootstrap` 直返快照，`/api/overview?only=cache_stats` 进设置页才拉取；常规启动 1s 后仅读单文件 JSON 零 SQL 水合 `data/nl_vocab_snapshot.json`；15s 保护窗后错峰优先幂等补齐 `idx_ai_work_tags_vocab_cover` → 目录对账 → 自跑增量插件（不改 `run_mode`）→ 间隔 5s 逐库预热 FTS5（库间 1s）→ 维护管线末尾刷新 AI 词库快照（已精确命中磁盘指纹时为 0ms no-op）；仅 `--autostart`/`--silent` 延迟 8s 跑 `run_background_prewarm()`。
2. **缩略图零 `stat` 命中**：`core/thumbs/` 懒加载 `PIL`/`httpx`；`thumbs_cache.db` `(kind, size_bytes)` 覆盖索引 + DB 侧 `8192` 媒体路径 LRU + `file_size`/`file_mtime` 校验；LIFO 门控、WebP `method=1`、`abort_check` 断连快撤。
3. **媒体 206 零拷贝直出**：`/api/media/{id}/{idx}` 与 `/api/audio/{id}` 严格走 HTTP `206 Partial Content` 分块流式输出。
4. **大列表分批与代际取消**：`ArtistFolderView` 首批 240 + 后台 1200 分批 + `shallowRef`/`markRaw` + `AbortController`；`JustifiedGrid` 视口优先与滚动停顿取图。
5. **分库、多副本与检索语义**：插件 DB 仅存相对路径、内置本地源 `data/local.db` 存规范化绝对路径（`PRAGMA user_version = 17`）；跨目录文件复用、图集双目录共存与暂存晋升统一经 `core/plugin_sdk.py` 原子原语（`atomic_link_or_copy` / `atomic_link_or_copy_tree` / `atomic_promote_file`），多副本索引仅在爬虫子进程运行期加载，冷启动与缩略图热路径保持零 `os.stat`；入库与全盘重扫统一通过 `resolve_inherited_favorite` 继承红心，并按 `group_type` 隔离跨目录迁移、单侧回收站与 sibling 归属私有元数据；自由词匹配 ID/标题/正文/`alt_text`/非作者标签（配 `data/tag_translations.json` 双向扩词及按活跃阈值过滤的 `ai_work_tags`），支持 `rating:` 语法，不匹配画师名及 EHentai `artist`/`cosplayer`/`group` 标签。
6. **单后端多窗口隔离**：共用单后端与 WS；主窗关闭藏托盘（`@@VISIBLE:0@@`），`--secondary` 副窗无托盘且关闭不覆写主窗状态；彻底退出收口副窗与子进程。
7. **本地 AI 低扰动标注**：批标注严格隔离于复用 `.venv` 的 ONNX 低优先级子进程（WD14 标注 + WD14 分级；批间 pacing + CPU 预取 + 微事务 `< 30ms` + 500ms~1s 节流 WS），绝不抢占 WebView2/DWM 显卡；调展示阈值零 GPU 重跑，经 `ThresholdFtsRefresher` 低优先级异步刷新 `works_fts`。
8. **长视频与伴随资产非阻塞交互**：短视频 `DetailVideoPlayer.vue` 保持零改动，由 `shouldUseLongVideoPlayer.ts` 自适应分流至 `LongVideoPlayer.vue`；Canvas 2D 弹幕调度器与评论懒分页严格绑定 `AbortController` + 代际校验防快速切集/拖拽串台，伴随封面缺失回退视频首帧时强制 `no-store` 以保证后续补全立即可见。
