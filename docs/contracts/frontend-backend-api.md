# 前后端接口契约 (Frontend ↔ Backend API)

> **对应实现**：[core/server/](../../core/server/)、[core/routes/](../../core/routes/)、[ui/src/api.ts](../../ui/src/api.ts)、[ui/src/types.ts](../../ui/src/types.ts)、[ui/src/App.vue](../../ui/src/App.vue)、[ui/src/composables/](../../ui/src/composables/)  
> **传输协议**：本地 `127.0.0.1` HTTP/1.1（Keep-Alive + `206 Partial Content` Range 流式直出） + WebSocket (`websockets.asyncio.server`)  
> **安全边界**：仅放行本机 Origin（`http(s)://127.0.0.1[:port]`、`localhost[:port]`、`[::1][:port]`，响应回显 `Access-Control-Allow-Origin` 与 `Vary: Origin`）及无 `Origin` 的本机直连请求；外部来源 `Origin` 统一返回 `403 Forbidden`。HTTP 请求体上限 `16 MB`（`MAX_REQUEST_BODY_BYTES`），非法 `Content-Length` / 非法 JSON 返回 `400`，超限返回 `413`。

---

## 一、REST HTTP API 契约

> **内部协调路由**：另设 3 条内部限流路由 `POST /api/internal/ratelimit/{acquire,release,backoff}`（`core/routes/internal.py`），仅限本机插件子进程持 `x-phanes-token` 调用，非前端公开 API。

### 1. 系统、健康检查与多窗口控制

| 方法与路径 | 请求体 / 查询参数 | 响应结构 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET /api/health` | 无 | `{"ok": true, "pid": int, "base_url": str, "ws_url": str, "windows": int}` | 用于二次启动单实例后端探测 |
| `POST /api/window/new` | `{"prefer_restore_hidden"?: bool}` | `{"ok": bool, "error"?: str}` | 若主窗口隐藏于托盘且 `prefer_restore_hidden=true`，优先发送 `RESTORE` 唤醒主窗口；否则新建级联互通窗口 |
| `GET\|HEAD /api/app-icon` | 无 | `image/svg+xml` / `image/x-icon` | 优先返回矢量 `host/phanesdb.svg`，缺失时回退 `host/phanesdb.ico` |
| `POST /api/system/open` | `{"action": "url"\|"folder"\|"select_file"\|"plugins_dir", "target": str}` | `{"ok": true}` | 调用系统浏览器或资源管理器打开目标；Windows 下 `select_file` 走原生 Win32 `SHOpenFolderAndSelectItems` 定位文件或目录（兼容空格与逗号），目标缺失返回 `404` |
| `POST /api/system/pick-folder` | `{"initial_dir"?: str, "title"?: str}` | `{"ok": true, "path": str, "cancelled": bool}` | 弹出系统原生文件夹选择框并返回所选目录路径 |
| `POST /api/system/pick-file` | `{"initial_dir"?: str, "title"?: str, "kind"?: "wallpaper"}` | `{"ok": true, "path": str, "media_kind": "image"\|"video"\|"", "cancelled": bool}` | 弹出系统原生图片/视频文件选择对话框（经 `asyncio.to_thread` 非阻塞执行） |

---

### 2. 首屏启动、总览、图库与检索

#### `GET /api/bootstrap`
单次请求完成首屏渲染所需的全部元数据（支持冷启动磁盘快照秒开；内容分级过滤激活时如 `teen_mode=true` 或 `content_filter_ratings` 非全选，跳过未过滤的 `bootstrap_snapshot.json`，直走实时过滤构建，`from_snapshot: false`）：
- **响应字段**：
  - `ws_url: string` — WebSocket 服务地址
  - `summary: SummaryCounts` — 总览统计（含各库明细 `databases[]`）
  - `creators_tree: Record<string, CreatorItem[]>` — 左侧「所有画师」多级树（按 `source` 分组）
  - `initial_gallery: { sort_by, total, offset, limit, items } | null` — 与当前 `gallery_sort_by` 匹配的图库第 1 页（实时构建 `limit=20`，后台预热缩略图切片上限 `35`），前端用于首帧零额外往返直出
  - `from_snapshot: boolean` — `true` 表示本次来自 `data/bootstrap_snapshot.json`，后端已异步调度实时库校对并通过 WS `overview_snapshot` 推送更新
  - `plugins: PluginItem[]` — 插件列表（`probe_env=false`，避免阻塞首屏）
  - `plugins_dir: string`
  - `settings: AppSettings`
  - `source_meta: Record<string, SourceDisplayMeta>` — 核心内置非插件数据源（如 `local` 本地文件夹）声明式展示元数据（`label`/`short_name`/`badge`/`badge_tone?`/`sort_order?`/`is_local_folder?`），供前端零站点硬编码渲染徽标与分组
  - `cache_stats: CacheStats`
  - `scan_state: { scanning: bool, stage: str, last_result: any }`
  - `update_status: UpdateStatus` — 当前 Git 仓库版本与更新检查缓存状态

#### `GET /api/overview`
- **查询参数**：`only`（可选；传 `only=cache_stats` 时仅返回 `{"cache_stats": CacheStats}`，供「设置」页按需拉取）
- **响应**：`{"summary": SummaryCounts, "creators_tree": Record<string, CreatorItem[]>, "source_meta": Record<string, SourceDisplayMeta>, "cache_stats": CacheStats}`（或 `only=cache_stats` 时仅 `{"cache_stats": CacheStats}`）

#### `GET /api/gallery`
- **查询参数**：`offset` (`>= 0`, 默认 `0`)、`limit` (`1..200`, 默认 `40`)、`search` (筛选词)、`sort_by` (`published_desc` | `crawled_desc` | `works_desc` | `name_asc`, 默认 `works_desc`；兼容旧值 `updated_desc` 自动归一化为 `crawled_desc`，未知值回退 `works_desc`)、`source` (可选；传入未注册数据源返回 `404`)、`preview_limit` (可选 `1..12`, 默认 `4`；控制每个创作者/文件夹批量挂载的 `preview_works` 上限，供经典图库与沉浸模式文件夹聚簇视图复用)、`include_virtual_authors` (可选 `1`/`true`；提供 `search` 时同时合并仅存在于 `works.author_name`/`author_handle` 且无本地文件夹的虚拟作者条目，`id=0, is_virtual=true, has_folder=false`，并与真实创作者按 `(source, handle.lower())` 去重，批量挂载 `preview_works`)
- **响应**：`{"total": int, "offset": int, "limit": int, "items": CreatorItem[]}`（每条 `CreatorItem` 附带 `latest_published_at`、`latest_crawled_at` 与兼容别名 `latest_updated_at` [= `latest_crawled_at`]）
- **站点分组约定**：
  - `twitter` / `pixiv`：每条 `CreatorItem` 对应一位画师，附带最多 4 条 `preview_works`。
  - `ehentai`：每条 `CreatorItem` 对应一个收藏夹（如 `Favorites 0`），`preview_works` 为该收藏夹最近最多 4 本图集封面（单本图集为多图 `WorkItem`，`media_count` 为总页数）。
  - `douyin`：每条 `CreatorItem` 对应一个收藏夹分组（如 `收藏夹/{收藏夹名称}`）或目标创作者，附带最多 4 条 `preview_works`。
  - `jmcomic`：每条 `CreatorItem` 对应账号收藏夹、`本地收藏` 或作者目录，附带最多 4 条多图/多话本子封面。
  - `hunter`：每条 `CreatorItem` 对应已收编作品的图源分组（如 `PIXIV` / `DANBOORU`），附带最多 4 条 `preview_works`。
  - `local`：每条 `CreatorItem` 对应一个手动挂载或媒体库根下自动发现的本地文件夹（`group_type="local_folder"`），附带最多 4 条 `preview_works`。
  - 排序语义：`published_desc`（「最近更新」）按创作者未删作品最大 `published_at` 降序，`crawled_desc`（「最近入库」）按未删作品最大 `crawled_at` 降序，`works_desc`（「作品数」）按 `work_count` 降序，`name_asc`（「名称」）按 `display_name` 升序；内容分级过滤激活时通过部分覆盖索引 CTE 动态重算上述统计与时间戳。

#### `GET /api/search/suggest`
- **查询参数**：`q`、`limit` (`2..24`, 默认 `10`)
- **响应**：`{"creators": [...], "tags": [...], "work_matches"?: int}`
- **契约说明**：即使主内容区自由搜索排除了作者名称，本接口仍完整返回匹配的作者/画师（含 `has_folder` 标记）与标签建议供顶栏下拉框展示。

#### `POST /api/search/nl-tags`
- **请求体**：`{"query": str, "source"?: str, "model"?: str, "reasoning_effort"?: "off"|"low"|"medium"|"high"|"max"}`（可选 `model` 去空白非空时与合法 `reasoning_effort` 一并通过 `config_override` 临时覆盖当前检索请求，不写盘）
- **成功响应**：`{"ok": true, "raw_query": str, "groups": [{"tags": str[], "expr": str, "display_tags": [{"name", "zh", "count"}]}], "boolean_query": str, "dropped_tags": str[], "rounds": int, "tool_calls_count": int, "vocab_size": int, "model": str, "elapsed_ms": int, "vocab_ms": int, "total_ms": int}`（`elapsed_ms` 仅计 LLM 调用耗时，`vocab_ms` 为词库快照获取耗时，`total_ms` 为请求端到端总耗时）
- **业务失败响应**（HTTP 400：`empty_query` / `invalid_json`；HTTP 200，严禁静默降级为自由文本检索）：`{"ok": false, "error_code": "llm_unconfigured"|"llm_unreachable"|"llm_timeout"|"llm_auth_error"|"llm_rate_limit"|"llm_content_filter"|"llm_network_error"|"empty_vocab"|"no_tags_matched"|"response_format"|"llm_error", "error": str}`
- **契约说明**：后端聚合全部分库真实有效标签（原站 `work_tags` + 活跃阈值 `ai_work_tags`，结合模块级只读缓存的结构化 `tag_categories.json` 分类元数据，严格过滤 `count > 0`），并采用 **SWR（Stale-While-Revalidate）+ Singleflight + 30s 软冷却** 内存快照缓存（DB 写入/epoch 漂移时 0ms 返回旧快照，冷却期满后仅启动 1 个守护线程异步重建；冷启动并发仅扫一次库），按 `(api_base, api_key, proxy, use_system_proxy, timeout_sec)` 复用 Keep-Alive LLM 连接池，向 OpenAI 兼容 LLM 暴露经 2-gram 索引加速且严格按热度降序截断的 `search_tags(keywords, limit)` 工具（上限 3 轮 Tool Calling），解析 JSON 字符串数组后经本地词库白名单硬校验生成合规 `boolean_query`，前端再直接复用 `GET /api/works?query=...` 执行 SQLite 布尔检索（剔除单个条件组时仅本地重算查询，不重复请求 LLM）。
  - 词库冷建未就绪且等待超过 `1.8s` 时，后台继续完成全量构建落盘，当前请求无缝切换 `LiveProbeVocab`（按关键词候选 + O(1) 索引点查 `LIMIT 1` 白名单校验，排除回收站与按阈值过滤，仍严格隔离 `source`）。
  - LLM 请求设有整体预算上限（`min(max(timeout_sec, 60), 180)`s）、剔除 `stream`/`stream_options` 并响应 `cancel_event` 与 `ctx.is_disconnected()`；前端 `api.nlTagSearch` 配置 `95s` 超时并区分超时与用户取消。

#### `GET /api/works`
- **查询参数**：`creator_id`、`favorites_only` (`1`/`true`)、`source`、`work_kind` (`all` | `works` | `galleries`, 默认 `all`；按 `SourceCapabilities.work_as_folder` 筛选与跨库剪枝，`all` 不过滤，非法或空值回退为 `all`；收藏夹模式传 `all`)、`media_type` (`all` | `image` | `video` | `gif` | `live_images` | `text`；`source=douyin` 时 `image`/`video`/`live_images`/`text` 分别对应抖音 `post_type` 的图片/常规视频/图文视频/纯文字四类，缺失 `post_type` 的旧扫盘记录按 `has_video` 与伴随音频兜底)、`rating_level` (`all_ages` | `r15` | `r18` | `r18g` | `unrated`)、`query`、`author_handle`、`exclude_author` (可选 `1`/`true`，仅影响自由词项：排除 `author_text`/`creator_text`、`creators` 兜底及 `artist`/`cosplayer`/`group` 命名空间标签，不影响显式 `@author` 语法)、`sort_by` (`published_desc` | `published_asc` | `page_asc` | `likes_desc` | `crawled_desc` | `favorited_desc`)、`offset`、`limit` (`1..15000`, 默认 `3000`)
- **响应**：`{"total": int, "offset": int, "limit": int, "items": WorkItem[], "timeline": TimelineBucket[], "date_range": str, "query_parsed": object, "elapsed_ms": float}`（`WorkItem` 含 `crawled_at` 与轻量 `has_audio?: boolean`；检索命中正向标签时，对非图集多图作品投影最优命中分页缩略图与 `media_index`，图集 `work_as_folder=true` 保持书本封面；`TimelineBucket` 含 `key`/`label`/`major_label`/`mode` (`published` | `crawled` | `likes` | `favorited` | `page`)/`year`/`month`/`day?`/`first_index`/`count`，随 `sort_by` 动态生成）

#### `GET /api/tag-translations`
- **查询参数**：`q` (可选)、`limit` (`1..500`, 默认 `50`)
- **响应**：`{"stats": {"count": int, "updated_at": int, "path": str}, "items": [...]}`

---

### 3. 作品详情、收藏、删除与画师详情

| 方法与路径 | 参数 / 请求体 | 响应 | 备注 |
| :--- | :--- | :--- | :--- |
| `GET /api/works/{id}` | `?source=...` | `WorkDetail`（附带 `is_likes_folder`、`can_move_favorite`、`supports_online_unfavorite`、`supports_move_favorite`、`author_creator_id`；`work_as_folder=true` 时附带 `full_folder_path`；随文件夹软删时附带 `trash_folder_info`） | 含完整未截断正文、外链、`tags[]`（仅含原站标签，自动补全词典译名）、独立 `ai_tags[]` 与 `media_files[i].ai_tags[]`（每项含 `score`、`tag_source`、`ai_category`、`ai_zh_category`、`ai_subcategory`、`ai_zh_subcategory`、`ai_category_order`、`note`）、`media_files[]`、`has_audio`、伴随音频元数据 `extra_metadata.audio`、原作者对应本地创作者文件夹 ID `author_creator_id`（无独立文件夹时为 `null`）、图集根目录绝对路径 `full_folder_path`（仅 `work_as_folder` 站点）及所在文件夹角色与能力标记；若作品属于已隔离回收站文件夹，自动将不存在的原路径重映射至 `.phanes_trash/` 并返回 `trash_folder_info: {folder_id, display_name, trashed_at, expires_at, remaining_days}` |
| `POST /api/works/{id}/refresh-metrics` | `{"source"?: str, "force"?: bool}` | `{"ok": bool, "skipped"?: bool, "reason"?: str, "metrics"?: {...}, "stats_extra"?: Record<string, int>, "metrics_synced_at"?: int, "error"?: str}` | 仅对 `manifest.supports_work_metrics_refresh=true` 且具备 `fetch_work_metrics` Hook 的站点（如 `pixiv` / `bilibili`）生效；已含 `extra_metadata.metrics_synced_at` 时直接短路返回，失败进入 5 分钟冷却并做并发去重，成功后原子写入指标与 `extra_metadata.stats_extra`（最多 16 个非负整数扩展键）并广播 WS `work_online_updated` |
| `GET /api/works/{id}/danmaku` | `?media_index=0&source=...` | `{"v"?: int, "items": [time_ms, mode, font_size, color, text, weight][]}` | 通用视频伴随弹幕只读接口（`core/routes/video_sidecars.py`）；`Cache-Control: public, max-age=3600`；`media_index` 非法返回 `400`，伴随文件不存在/跨 root 越界返回 `404`，JSON 损坏返回 `422` |
| `GET /api/works/{id}/subtitles/{lan}` | `?media_index=0&source=...`（`lan` 须匹配 `^[A-Za-z0-9_-]{1,32}$`） | `{"v"?: int, "lan": str, "lan_doc": str, "is_ai": bool, "cues": [start_ms, end_ms, text][]}` | 通用视频伴随外挂字幕只读接口；`Cache-Control: public, max-age=3600`；非法 `lan` 或 `media_index` 返回 `400`，缺失返回 `404`，JSON 损坏返回 `422` |
| `GET /api/works/{id}/comments` | `?source=...&offset=0&limit=20`（`limit` 钳位 `1..50`） | `{"total_count": int, "archived_count": int, "offset": int, "limit": int, "has_more": bool, "pinned": CommentNode \| null, "items": CommentNode[]}` | 通用视频归档热评只读分页接口；缺失返回 `404`，格式无效返回 `422` |
| `DELETE /api/works/{id}` | `?delete_files=1\|0&source=...` | `{"deleted_work_id": int, "removed_disk_files": int}` | 删除作品记录，勾选删文件时同步清理视觉媒体与伴随音频；成功后广播 WS `work_deleted` |
| `POST /api/works/{id}/favorite` | `{"is_favorite"?: bool, "source"?: str}` | `{"id", "source", "work_id", "is_favorite", "favorited_at", "favorite_count"}` | 按 `(source, work_id)` 整条推文/图集级切换，成功后广播 WS `favorite_toggled` |
| `POST /api/works/{id}/online-unfavorite` | `{"source"?: str, "actions"?: ("like"\|"bookmark")[], "also_delete_local"?: bool}` | `{"ok": true, "source", "work_id", "results", "queued"?: bool, "message"?: str, "also_delete_local", "deleted_local", "removed_disk_files", "extra_metadata"?}` | 调用 Pixiv / Twitter / Douyin / Bilibili 在线取消收藏（Twitter 支持勾选取消喜欢与/或书签；Douyin 仅在抖音爬虫任务运行中时复用爬虫已有 CDP 连接即时取消，未运行爬虫或 RPC 未完成时不连接调试浏览器，直接原子入队 `plugins/douyin/data/pending_unfavorite.json` 并返回 `queued: true`）；勾选删除本地时广播 WS `work_deleted`，否则记录 `extra_metadata.online_unfavorited` 并广播 WS `work_online_updated` |
| `POST /api/works/batch-online-unfavorite` | `{"ids": int[], "source": str, "actions"?: ("like"\|"bookmark")[], "also_delete_local"?: bool, "throttle_sec"?: float}` | `{"ok": bool, "partial": bool, "source", "succeeded": [...], "failed": [...], "deleted_work_ids": int[], "removed_disk_files": int, "aborted_early": bool}` | 按序节流批量执行在线取消收藏（Douyin 仅在爬虫运行中时复用爬虫 RPC 即时取消，未运行爬虫时直接原子入队 `pending_unfavorite.json`，默认同步删除本地并广播 WS `work_deleted`），遇登录态失效或 429 自动熔断中止后续请求 |
| `POST /api/works/blacklist` | `{"ids": int[] \| "id": int, "series_ids"?: int[], "series_id"?: int, "source": str, "delete_files"?: bool, "reason"?: str}` | `{"ok": true, "source", "blacklisted": [...], "deleted_work_ids": int[], "removed_disk_files": int, "not_found_ids": int[]}` | 将单条/批量作品（或整组多话系列）写入对应插件分库 `work_blacklist` 并同步删除本地文件与作品记录，逐条广播 WS `work_deleted` |
| `GET /api/creators/{id}` | `?source=...` | `CreatorItem`（附带 `is_likes_folder: bool`、`can_move_favorite: bool`、`supports_online_unfavorite: bool`、`supports_move_favorite: bool`） | 画师或收藏夹完整详情及文件夹角色/在线取消收藏/移动收藏夹能力标记 |
| `POST /api/works/move-favorite` | `{"ids": int[] \| "id": int, "source": str, "target_folder_id": str, "throttle_sec"?: float}` | `{"ok": bool, "partial": bool, "source", "target_folder": {"folder_id", "name", "creator_id"}, "moved": [...], "moved_series"?: [...], "skipped": [...], "failed": [...], "moved_count": int, "queued_count": int, "aborted_early": bool}` | 跨收藏夹移动单条或批量作品（严格先远端后本地：EHentai/JMComic 即时移动，Douyin 爬虫运行中走 RPC 即时移动、未运行时原子入队 `pending_move_favorite.json`；本地原子迁移图集目录或单文件+伴随音频并原地对账 DB、失效路径 LRU），遇 429/鉴权失效自动熔断，成功后广播 WS `work_moved` |
| `GET /api/trash` | `?source=...&action_type=all\|delete\|blacklist\|unfavorite\|folder&offset=0&limit=300` | `{"total", "offset", "limit", "items": TrashItem[], "folders": TrashFolderItem[], "folder_count": int, "trash_count": int}` | 分页查询回收站条目（`action_type=folder` 仅返文件夹列表，`all` 或留空同时返回作品与文件夹；每个 `TrashFolderItem` 通过单库窗口函数批量附带最多 6 张 `preview_works[]`，严格排除单删作品并遵守内容分级过滤，开启过滤时非允许封面 `cover_work_row_id` 自动回退至首张允许预览或 `null`；同 `group_key` 多收藏夹联动副本合并展示，附带 `linked_count`/`remaining_days` 及走 `media_files` 索引聚合的 `photo_count`/`video_count`/`total_bytes`） |
| `POST /api/trash` | `{"action_type": "delete"\|"blacklist"\|"unfavorite", "items": [{id, source}] \| "ids"+"source", "actions"?: string[], "reason"?: str, "retention_days"?: int}` | `{"ok": true, "action_type", "trashed_work_ids", "trashed_items", "trashed_count", "not_found_ids"?: int[], "trash_count"}` | 免确认软删除入回收站（默认 30 天到期）；`blacklist` 同步写入 `work_blacklist` 并联动同 `work_id` 副本；声明 `unfavorite_cascades_favorite_folders` 的插件（如抖音）自动联动该作品全部收藏夹副本；广播 WS `work_deleted` 与 `trash_updated` |
| `POST /api/trash/restore` | `{"items": [{id, source}] \| "ids"+"source"}` | `{"ok": true, "restored_work_ids", "restored_items"?: [...], "restored_count", "unblacklisted_work_ids", "trash_count"}` | 取消操作并毫秒级无损还原（联动同 `group_key` 副本、撤销黑名单、重建 FTS 与创作者统计），广播 WS `trash_updated` 与 `library_updated` |
| `POST /api/trash/purge` | `{"items": [{id, source}] \| "ids"+"source", "force_local"?: bool}` | `{"ok": bool, "purged_work_ids", "purged_count", "removed_disk_files", "failed": [...], "trash_count"}` | 彻底清除指定回收站条目（对 `unfavorite` 项同 `group_key` 仅执行一次远端取消收藏，远端失败则保留并回报）；广播 WS `trash_updated` |
| `POST /api/trash/empty` | `{"source"?: str, "force_local"?: bool}` | 同 `/api/trash/purge`（另附 `purged_folders` 与 `purged_folder_count`） | 清空全部回收站作品与文件夹（`source` 非空时仅限该分库）并执行挂起的在线取消收藏与本地文件清理 |
| `GET /api/trash/folders/{id}/works` | `?source=...&offset=0&limit=60`（`source` 必填，`limit` 钳位 `1..200`） | `{"ok": true, "folder": TrashFolderItem, "total": int, "offset": int, "limit": int, "has_more": bool, "items": WorkItem[]}` | 分页浏览指定回收站文件夹内随文件夹软删的作品（排除单删作品，严格遵守内容分级过滤；缺 `source` 返 `400`，未知源或不存在返 `404`；`items[]` 对齐 `/api/works` 并附带 `caption`、`is_favorited`、`trashed_at`） |
| `GET /api/trash/folders/preview` | `?source=...&creator_id=...` | `{"ok": true, "source", "creator_id", "display_name", "handle", "folder_rel_path", "in_target_list": bool, "target_summary": str, "is_likes_folder": bool, "supports_online_unfavorite": bool, "local_favorite_count": int, "work_count": int, "media_count": int, "photo_count": int, "video_count": int, "total_bytes": int, "crawler_running": bool, "is_local_source": bool}` | 预览删除插件文件夹的影响范围、目标列表联动信息与爬虫运行态（缺参 `400`，不存在或已在回收站 `404`） |
| `POST /api/trash/folders` | `{"source": str, "creator_id": int, "online_unfavorite"?: bool, "skip_config_unlink"?: bool, "removed_target_payload"?: object, "retention_days"?: int}` | `{"ok": true, "folder": TrashFolderItem, "config_unlinked": bool, "config_summary": str, "trash_count": int}` | 将非 `local` 插件文件夹同盘原子隔离至 `.phanes_trash/` 并软删入 `trash_folders`（自动取消该文件夹后台任务与排队爬虫任务，可选同步从插件目标列表解绑；`local` 源返回 `400`，爬虫运行中或冲突返回 `409`）；广播 WS `trash_updated(action="folder_trashed")` 与 `library_updated` |
| `POST /api/trash/folders/restore` | `{"items": [{id, source}] \| "id"+"source"}` | `{"ok": bool, "restored_folders": [...], "restored_count": int, "config_restored_count": int, "config_summaries": str[], "failed": [...], "trash_count": int}` | 无损还原回收站文件夹并按 `config_restore_json` 尝试恢复插件目标列表配置联动；广播 WS `trash_updated(action="folders_restored")` 与 `library_updated` |
| `POST /api/trash/folders/purge` | `{"items": [{id, source}] \| "id"+"source", "force_local"?: bool}` | `{"ok": bool, "purged_folders": [...], "purged_count": int, "removed_disk_files": int, "failed": [...], "deferred": [...], "trash_count": int}` | 彻底清除指定回收站文件夹及 `.phanes_trash/` 隔离目录（勾选 `online_unfavorite` 时仅对无他夹副本的作品执行远端取消收藏，失败保留）；广播 WS `trash_updated(action="purged_folders")` 与 `library_updated` |

---

### 4. 媒体、缩略图与头像流式接口

| 方法与路径 | 查询参数 | 响应特性 |
| :--- | :--- | :--- |
| `GET\|HEAD /api/thumb/{work_id}[/{idx}]` | `?h=420` (`120..900`)、`&p=0\|1\|2`（可选优先级：`0`=当前视口、`1`=近视口、`2`=后台预取，缺省 `0`）、`&source=...`（`/{idx}` 可省，默认 `0`） | 异步生成保比例 WebP (`method=1`, `quality=82`)；按优先级 + 同级 LIFO 调度并隔离图片/缓存/视频并发槽；支持 `RequestContext.is_disconnected`（`writer.is_closing()` + `reader.at_eof()` / `_exception`）断连快退与异步 `ffmpeg` 秒杀；当 `idx == 0` 且站点启用 `supports_video_sidecars` 并存在有效磁盘伴随封面（`extra_metadata.cover`）时优先使用伴随封面并下发 `Cache-Control: public, max-age=31536000, immutable`；若伴随封面缺失（`sidecar_cover_missing`）回退至视频抽帧或遇兜底占位图时返回 `Cache-Control: no-store, max-age=0`（兜底占位图另附 `X-Phanes-Thumb-Fallback: 1`） |
| `GET\|HEAD /api/avatar/{creator_id}` | `?source=...` | 优先拉取/读取本地头像缓存，无头像时自动裁切首张作品为 `160×160` 方形 WebP；`Cache-Control: public, max-age=86400` |
| `GET\|HEAD /api/media/{work_id}[/{idx}]` | `?source=...`（`/{idx}` 可省，默认 `0`） | 原图与 MP4 视频零拷贝 `Accept-Ranges: bytes` / `206 Partial Content` 分块直出（若原文件不在磁盘且所属文件夹位于回收站隔离目录内，自动经分级过滤与边界校验后回退到 `.phanes_trash/`） |
| `GET\|HEAD /api/audio/{work_id}` | `?source=...` | 作品伴随音频（`.mp3` / `.m4a`）零拷贝 `Accept-Ranges: bytes` / `206 Partial Content` 分块直出（严格路径边界校验，原路径缺失时同样支持回收站文件夹隔离目录安全回退，不存在返回 `404`） |
| `GET\|HEAD /api/wallpaper/media` | 无（严禁通过 URL/请求体传入任意路径以防 LFI） | 仅读取 `preferences.wallpaper.media_path` 经白名单扩展名（`.png`/`.jpg`/`.jpeg`/`.webp`/`.gif`/`.bmp`/`.avif`/`.mp4`/`.webm`/`.mov`/`.m4v`）与 `os.path.isfile` 校验后的本机文件；零拷贝 `206 Partial Content` 分块直出，`Cache-Control: no-cache`；空路径或文件缺失返回 `404`，非法扩展名返回 `403` |

---

### 5. 库扫描、全局设置、缓存与插件控制

| 方法与路径 | 请求体 | 响应 |
| :--- | :--- | :--- |
| `POST /api/library/scan` | `{}` | `{"ok": true, "started": true}` |
| `GET /api/local-folders` | 无 | `{"media_library_root": str, "folders": LocalFolderItem[], "excluded_auto_folders": str[]}`；合并手动 `local_library.folders` 与生效媒体库根目录下自动发现的非插件一级子目录（`LocalFolderItem`: `{path, name, origin: "manual"\|"auto", exists}`） |
| `POST /api/local-folders/add` | `{"path": str}` | `{"ok": true, "path": str, "scan": object, "media_library_root", "folders", "excluded_auto_folders"}`；校验路径存在且未与插件库目录重合/嵌套（否则 `400`），写入 `local_library.folders`、增量扫描入 `data/local.db` 并广播 WS `library_updated(plugin_id="local")` |
| `POST /api/local-folders/remove` | `{"path": str}` | `{"ok": true, "path": str, "removed": {"removed_creators", "removed_works", "removed_media_files"}, "media_library_root", "folders", "excluded_auto_folders"}`；仅移除配置与 `data/local.db` 记录（自动发现目录追加至 `excluded_auto_folders`），**严禁删除任何磁盘文件**；广播 WS `library_updated(plugin_id="local")` |
| `POST /api/local-folders/restore-auto` | `{"path"?: str}`（留空恢复全部已排除自动目录，非空仅恢复指定路径） | `{"ok": true, "scan": object, "media_library_root", "folders", "excluded_auto_folders"}`；从 `excluded_auto_folders` 移除后增量重扫入 `data/local.db` 并广播 WS `library_updated(plugin_id="local")` |
| `GET /api/settings` | 无 | 脱敏后的 `AppSettings`（`plugins_global.llm.api_key` 与 `plugins_global.nl_search.api_key` 均以 `••••••••` 掩码下发） |
| `POST /api/settings` | 部分补丁 `{"preferences"?: ..., "plugins_global"?: ..., "ai_tagging"?: ..., "local_library"?: ..., "ui_state"?: ...}`（完整字段见 [storage-config-media.md](./storage-config-media.md)） | 合并持久化后脱敏的完整 `AppSettings`（提交 `••••••••` 自动还原磁盘真值）；含 `preferences.auto_start` 同步注册表；含 `preferences` 广播 WS `preferences_updated`；含 `plugins_global` 广播脱敏后的 WS `plugins_global_updated` 并在全局媒体库根目录变化时同步刷新各库根目录与广播 `library_updated`；含 `ai_tagging` 时同步更新推理 worker 配置并广播 WS `ai_tagging_updated` |
| `POST /api/settings/reset` | `{}` | `{"ok": true, "settings": AppSettings}`（脱敏视图）；将 GUI 偏好、插件全局默认配置与界面状态恢复为默认值（保留 `storage` 与 `plugins_global.paths.library_root` 路径）、关闭开机自启动注册表项并广播 WS `preferences_updated` / 脱敏后的 `plugins_global_updated` |
| `POST /api/llm/models` | `{"scope": "llm"\|"nl_search", "api_base"?: str, "api_key"?: str, "use_system_proxy"?: bool\|null, "proxy"?: str\|null}` | HTTP 200 成功：`{"ok": true, "api_base": str, "models": [{"id": str, "owned_by"?: str}], "reasoning_efforts": ["off", "low", "medium", "high", "max"], "elapsed_ms": int}`；业务/上游失败统一 HTTP 200（请求体 JSON 非法返回 HTTP 400）：`{"ok": false, "error_code": str, "error": str, "reasoning_efforts": string[]}`。掩码 `••••••••` 或空 Key 按最小权限安全还原（`scope="nl_search"` 换 `api_base` 绝不继承 `nl_search.api_key` 或 `llm.api_key`）；本机回环允许空 Key 且强制直连；仅允许 `http://`/`https://` 并兼容 OpenAI `data`、Google/Ollama `models` 与顶层数组三种响应格式；错误文本全量脱敏 |
| `GET /api/theme` | 无 | `ThemeConfig`（`data/config/theme.json` 规范化视图：`version`/`preset`/`seed`/`overrides`/`appBgOpacity`；损坏或高版本自动回退 `.bak` / 默认预设） |
| `PUT /api/theme` | `ThemeConfig` JSON 对象 | 规范化并原子落盘（先备份有效旧版至 `.bak`，再 `.tmp` → `os.replace`）后的 `ThemeConfig`；非法覆盖值逐项丢弃；成功后广播 WS `theme_changed`（含单调递增 `version`） |
| `POST /api/theme/reset` | `{}` | `{"ok": true, "theme": ThemeConfig}`；恢复默认 `dark` 预设与空覆盖并广播 WS `theme_changed` |
| `GET /api/backups` | 无 | `{"ok": true, "backups": MigrationBackupItem[], "total_count": int, "total_bytes": int}`；按 `manifest.json` 的 `update_id` 聚合更新批次（无 `update_id` 的历史备份单目录成一条），返回 `backup_id`/`version`/`label`/`migrations`/`dir_names`/`file_count`/`size_bytes`/`created_at`/`remaining_days` |
| `POST /api/backups/delete` | `{"backup_id": str}` | `{"ok": true, "deleted_dirs": int, "freed_bytes": int, "backups": ..., "total_count": int, "total_bytes": int}`；删除指定更新批次或单条历史备份目录（缺参或非法名称返回 `400`，未找到返回 `404`） |
| `POST /api/backups/clear` | `{}` | `{"ok": true, "deleted_dirs": int, "freed_bytes": int, "backups": ..., "total_count": int, "total_bytes": int}`；一键清理 `data/migration_backups/` 下全部迁移备份目录 |
| `GET /api/update/status` | 无 | `UpdateStatus`（自动识别 `update_mode`: `release` 正式版 / `git` 开发版 / `none`；含版本、提交摘要、`can_update`、`requires_full_package` 与 `release_url`） |
| `POST /api/update/check` | `{}` | 异步检查更新并返回最新 `UpdateStatus`（`release` 模式直连公开分发仓 Releases API 并带 ETag 缓存，零 Git/Node 依赖；`git` 模式走 Smart HTTP / `git fetch`）；有新更新时广播 WS `update_available` |
| `POST /api/update/apply` | `{}` | 拉起独立交接脚本 `tools/apply_update.py`，随后触发应用平滑退出、按渠道更新（`release` 下载并校验轻量更新包后原子替换且跳过本地构建；`git` 拉代码并按需构建）、执行增量数据迁移并自动重启 |
| `GET /api/plugins` | 无 | `{"plugins": PluginItem[]}`（带被动环境探活；每项附带本地零延迟计算的 `readiness` 与 `status.{active_task, queue, queue_size, readiness, verification}`，其中 `verification` 为 `{required, url, message, reason, supports_cookie_sync} \| null`） |
| `POST /api/plugins/probe-chrome` | `{"addr"?: str}` | `{"ok": true, "env": {ready, addr, mode, browser}}`；对指定（或全局）Chrome 调试地址执行本地被动探活（严禁发起 WebSocket 握手） |
| `GET /api/plugins/chrome-profiles` | `?addr=...` | `{"ok": true, "user_data_dir": str, "profiles": ChromeProfileItem[]}`；被动读取本机 `User Data/Local State` (`profile.info_cache`) 枚举 Chrome 账号列表（零 CDP 握手，仅展示用，配置落盘只保存 `profile_dir`） |
| `GET /api/plugins/cdp-status` | 无 | `{"ok": true, "status": {connected, connection_count, active_clients_count, connections}}`；纯内存返回 `CDPHub` 当前上游浏览器复用连接状态（严禁主动探测或握手 9222） |
| `POST /api/plugins/cdp-disconnect` | `{"addr"?: str}` | `{"ok": true, "disconnected": int, "status": CdpHubStatus}`；手动断开指定（或全部）已保活的上游 Chrome 连接、清理活跃租约新建临时页签并广播 WS `cdp_hub_status` |
| `POST /api/plugins/{id}/config` | 配置补丁 JSON | `{"ok": true, "config": ..., "plugin": PluginItem}`；广播 WS `plugin_updated` |
| `POST /api/plugins/{id}/sync-cookies` | `{}` | `{"ok": true, "status_text", "meta", "plugin": PluginItem}`；广播 WS `plugin_updated` |
| `POST /api/plugins/{id}/sync-collects` | `{}` | `{"ok": true, "count": int, "collects": [...], "status_text", "plugin": PluginItem}`；通过调试 Chrome 或账号接口手动获取收藏夹分组列表并写入 `crawler.known_collects`，广播 WS `plugin_updated` |
| `GET /api/plugins/{id}/favorite-folders` | 无 | `{"ok": true, "source": str, "folders": FavoriteFolderOption[]}`；零网络阻塞调用插件 `list_favorite_folders` Hook 返回可用于「移动收藏夹」的目标收藏夹列表（含 `can_be_target` 与现有作品计数） |
| `POST /api/plugins/{id}/target-previews` | `{"targets"?: string[], "preview_limit"?: int}` | `{"ok": true, "source": str, "items": Record<string, CreatorItem>}`；按目标名单（或 EHentai `favcat 0..9`）直查对应单库并返回带最新预览图的创作者映射 |
| `POST /api/plugins/{id}/resolve-targets` | `{"text": str, "list_key"?: str}`（亦兼容旧键 `"raw"`） | `{"ok": true, "targets": string[], "resolved": [{url, sec_user_id}], "failed": [{url, reason, message}]}`；统一经插件 `core_hooks.resolve_targets` 解析目标粘贴文本（前端不再重复维护站点正则；Douyin 自动解析分享口令中的 `v.douyin.com` 短链 302 跳转并提取 `sec_user_id`，零 CDP 连接；无 Hook 插件默认按空白与标点拆分） |
| `POST /api/plugins/{id}/actions/{action}` | `{"payload"?: object, "config_override"?: object}`（`action` 限 `^[a-z0-9_]+$`） | `{"ok": true, "status": "ok", "data": any}`；通用只读/自定义插件动作路由，调用 `core_hooks.run_action(action, payload, effective_cfg, action_ctx)`（兼容同步与 `async`，超时上限 `clamp(llm.timeout_sec + 60, 60, 240)`s，超时返回 `504`）；传入 `config_override` 时不落盘，先经 `restore_masked_secrets` 还原占位符 `••••••••`，与磁盘配置 `_deep_merge` 后再执行 `apply_global_plugin_fallback` 合成只读生效配置；未实现 Hook/不支持动作返回 `404`，`ValueError` 返回 `400`，其它异常返回 `500`，错误文本按 Schema 脱敏键与 `Bearer` 凭证统一脱敏 |
| `GET /api/plugins/{id}/jobs/{job_type}` | 无（`job_type` 限 `^[a-z0-9_]+$`；当前支持 `translate_existing_titles`） | `{"ok": true, ...JobState}`；查询插件后台长任务状态快照（空闲态返回轻量统计 `total_works`/`translated_works`/`pending_works`）；未知插件或不支持任务返回 `404`，非法 `job_type` 返回 `400`（`core/routes/plugin_jobs.py`） |
| `POST /api/plugins/{id}/jobs/{job_type}` | `{"payload"?: object, "config_override"?: object, "action_params"?: object}`（`config_override` 不落盘，经 `restore_masked_secrets` 还原后与磁盘配置合并并回退全局配置；`action_params` 覆盖 Schema `action_job.action_params`，如 `prefer_jp_content_text` / `jp_tag_namespace`） | `202 {"ok": true, ...JobState}`；参数非法或 LLM 未配置返回 `400`（`invalid_request` / `invalid_job_type` / `llm_not_configured`），未知插件或任务返回 `404`（`plugin_not_found` / `job_not_found`），同插件已有运行中同类任务返回 `409`（`job_already_running` 并附 `active_job_id`）。`JobState` 字段：`job_id`、`plugin_id`、`source`、`job_type`、`status`（`idle`\|`running`\|`completed`\|`cancelled`\|`failed`）、`total_works`、`translated_works`、`pending_works`、`processed_works`、`updated_works`、`updated_rows`、`skipped_works`、`failed_works`、`percent`、`model`、`error`（经 `redact_llm_secrets` 脱敏）、`started_at`、`finished_at` |
| `POST /api/plugins/{id}/jobs/{job_type}/cancel` | `{}` | `{"ok": true, ...JobState}`；协作式取消指定插件后台任务并保留已提交微批；未知插件/任务返回 `404`，非法 `job_type` 返回 `400` |
| `POST /api/plugins/{id}/start` | `{"mode"?: str, "single_creator"?: str, "max_pages"?: int}` | `{"ok": true, "already_running": bool, "status": PluginStatus}`（默认槽位已有任务运行时不重复拉起进程，返回 `already_running: true`） |
| `POST /api/plugins/{id}/stop` | `{"clear_queue"?: bool}`（默认 `true`） | `{"ok": true, "status": PluginStatus}`；`clear_queue=true` 时停止当前进程并清空待跑队列；`clear_queue=false` 时仅跳过当前任务并在子进程退出后自动继续下一条排队任务 |
| `POST /api/plugins/{id}/resume` | `{"sync_cookies"?: bool}`（默认 `false`） | `{"ok": true, "synced_cookies": bool, "status": PluginStatus, "plugin": PluginItem \| null}`；人工完成人机验证后调用，可选先重同步 Cookies（`sync_cookies=true` 且插件支持时，同步失败返回 `502` 且错误脱敏），清除 `status.verification` 并向运行中子进程发送 `RESUME\n` 指令（未运行返回 `409`，未知插件 `404`），广播 WS `plugin_status`（同步了 Cookies 时同时广播 `plugin_updated`） |
| `POST /api/plugins/{id}/crawl-target` | `{"target_ref"?: TargetRef, "targets"?: TargetRef[], "mode"?: "update"\|"traverse", "trigger"?: "auto_add"\|"manual", "max_pages"?: int}` | `{"ok": true, "plugin_id": str, "readiness": PluginReadiness, "results": CrawlTargetResultItem[], "status": PluginStatus}`；经插件 `core_hooks.resolve_single_crawl_target` 将结构化引用（`creator` 按 `(source, id)` 反查 / `config_target` / `collection`）解析为单目标任务；空闲直接启动、忙碌入 FIFO 去重队列（同 `dedup_key` 且 `update`→`traverse` 原地升级），不修改硬盘 `config.json` |
| `DELETE /api/plugins/{id}/queue/{task_id}` | 无 | `{"ok": true, "removed": bool, "task_id": str, "status": PluginStatus}`；从该插件待跑队列移除指定任务并广播 WS `plugin_status` |
| `POST /api/plugins/{id}/queue/clear` | `{}` | `{"ok": true, "cleared": int, "status": PluginStatus}`；清空该插件待跑队列（不影响当前运行中子进程）并广播 WS `plugin_status` |

### 6. 哈基米（多会话与 Rive 舞台）API (`core/routes/hunter/`)

| 方法与路径 | 请求体 / 查询参数 | 响应结构 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET /api/plugins/hunter/sessions` | `?include_archived=0\|1` | `{"sessions": HuntSessionItem[]}` | 列出捕猎会话（附加运行态 `running` / `runtime_state` 与各标签多站映射悬浮预览 `tag_previews`） |
| `POST /api/plugins/hunter/sessions` | `{"title"?: str, "policy"?: HuntPolicy}` | `{"ok": true, "session": HuntSessionItem}` | 新建会话（`HuntPolicy` 支持可选 `tag_lexicon` Danbooru/Pixiv v2 双站映射词表）并广播 WS `hunt_session_updated` |
| `GET\|PATCH\|DELETE /api/plugins/hunter/sessions/{sid}` | `PATCH`：`{"title"?: str, "policy"?: ..., "is_pinned"?: bool}` | `{"session": ...}` / `{"ok": true, "session": ...}` / `{"ok": true, "deleted": true}` | 读取/热更新（运行中子进程自动生效，`run_constraints.target_keep_count` 固定为 `30` 不可配）/删除会话，删除时先停止对应槽位子进程 |
| `GET /api/plugins/hunter/sessions/{sid}/messages` | `?limit=100&before_id=0` | `{"messages": HuntMessageItem[]}` | 拉取该会话历史对话消息 |
| `POST /api/plugins/hunter/sessions/{sid}/chat` | `{"content": str, "attached_work_ids"?: int[]}` | `{"ok": true, "user_message", "assistant_message", "session", "policy_diff"}` | 哈基米策略对话（输出含 `tag_lexicon` 的固定 JSON 配置，保护 `pinned_tags`，运行中可动态修改标签，**严禁自动开抓**），流式推送 WS `hunt_chat_delta` |
| `GET /api/plugins/hunter/sessions/{sid}/results` | `?decision=...&limit=200` | `{"items": HuntCandidateItem[]}` | 查询会话暂存/已入库候选作品列表（含 `original_url` 供入库按需拉取原图） |
| `GET\|HEAD /api/plugins/hunter/staging/{sid}/{cid}` | 无 | 二进制图片字节（缺失时 `404`） | 直出该候选本地暂存预览图或已入库正式图库文件（自动回查 `hunter.db` 兜底），供工作台无外链预览 |
| `POST /api/plugins/hunter/sessions/{sid}/results/{cid}/accept` | `{"also_favorite"?: bool}` | `{"ok": true, "candidate", "session", "work_row_id", "downloaded_original": bool}` | 显式「入库 / 收藏」：按需下载原图（失败回退本地预览图）写入 `hunter` 正式图库与 `hunter.db`、广播 `hunt_session_updated` 与 `library_updated` |
| `POST /api/plugins/hunter/sessions/{sid}/results/{cid}/reject` | `{}` | `{"ok": true, "candidate", "session", "removed_file"}` | 显式「丢弃」：物理删除暂存文件、在 `hunt_candidates` 标记 `rejected` 黑名单，绝不触碰主图库 |
| `POST /api/plugins/hunter/sessions/{sid}/start` | `{}` | `{"ok": true, "status": PluginStatus}` | 显式点击「老吴？内个！」后拉起 `instance_id=sid` 独立捕猎子进程（不限并发会话数） |
| `POST /api/plugins/hunter/sessions/{sid}/pause` | `{}` | `{"ok": true, "paused": bool, "status": PluginStatus}` | 向运行中会话槽位下发 `PAUSE` / `RESUME` 指令 |
| `POST /api/plugins/hunter/sessions/{sid}/stop` | `{}` | `{"ok": true, "status": PluginStatus}` | 停止对应会话子进程，库内 `stats.mascot_state` 复归 `waiting` 并广播 WS `hunt_mascot_state=aborted` |
| `GET\|HEAD /api/plugins/hunter/mascot-asset` | 无 | 二进制 `.riv`（缺失时 `404`） | 从固定默认目录 `plugins/hunter/assets/` 读取 `hajimi.riv`（或首个 `.riv`）；前端缺失时自动降级为轻量状态条；静态资源服务器已注册 `.wasm -> application/wasm` |

### 7. 跨图集多话系列 API (`core/routes/series.py`)

除按全局 `job_id` 查询/取消在途任务外，其余接口均必填 `source`（多库 `(source, id)` 联合寻址）；自动关联仅限 `manifest.work_as_folder` 站点且需 `plugins_global.llm` 可用。

| 方法与路径 | 请求体 / 查询参数 | 响应结构 | 说明 |
| :--- | :--- | :--- | :--- |
| `POST /api/series/auto-link` | `{"source", "creator_id", "mode"?: "incremental"\|"full"}` | `{"ok", "job_id", "total_buckets", ...}` | 启动异步 LLM 关联任务；同文件夹重复触发返回 `409` 并附在途 `active_job_id` |
| `GET /api/series/auto-link` | `?source&creator_id` | `{"ok", "job": SeriesAutoLinkJob \| null}` | 查询该文件夹在途任务 |
| `GET /api/series/auto-link/{job_id}` / `POST .../cancel` | 无（按 `job_id` 定位，不校验 `source`） | `{"ok", ...job}` | 查询 / 取消任务（已落库桶保留） |
| `GET /api/series` | `?source&creator_id` | `{"ok", "items": SeriesFolderSummary[]}` | 文件夹内系列摘要 |
| `GET /api/series/{id}` | `?source` | `WorkSeriesDetail`（`members[]`、展平 `chapters[]`：`key/work_row_id/work_id/member_index/work_title/title/dir_name/page_count/total_bytes/cover_media/media_files/source_url/full_folder_path`） | 系列详情与跨图集展平章节；不存在返回 `404` |
| `POST /api/series` | `{"source", "creator_id", "work_ids", "title"?}` | `{"ok", "series_id"}` | 手动建组（`origin=manual`, `is_locked=1`） |
| `PATCH /api/series/{id}` | `{"source", "title"?, "ordered_work_ids"?, "add_work_ids"?, "remove_work_id"?, "record_exclusions"?: bool}` | `{"ok", "series_id", "dissolved"?}` | 改名/调序/追加/移出单话（移出写负样本，剩余 < 2 自动解散） |
| `DELETE /api/series/{id}` | `?source&record_exclusions=1` | `{"ok"}` | 解散系列 |
| `POST /api/series/{id}/favorite` | `{"source", "is_favorite"?: bool, "desired"?: bool}` | `{"ok", "is_favorite"}` | 整组联动收藏（前端发送 `is_favorite`，后端同时兼容 `desired`） |

列表类接口（文件夹/图库预览/搜索/收藏流）对同系列多本折叠为单条，附加可选字段 `series_id` / `series_title` / `series_work_count` / `series_chapter_count` / `series_origin` / `series_is_locked`；`id` 与封面取第 1 话，时间取组内最新。`POST /api/works/move-favorite`、`/api/works/blacklist`、`/api/trash`、`/api/works/batch-online-unfavorite` 支持 `series_ids` 整组联动。

前端展平阅读：`App.vue` 持有 `activeWorkSeriesId`（随 `useNavHistory` 历史栈，不持久化到 `ui_state`）；`WorkFolderView` 传入 `seriesId` 时 `useWorkFolderLoader` 以 `GET /api/series/{id}` 的展平章节驱动章节列表，每页条目 `WorkItem.id = chapter.workRowId`；大图/条漫经 `DetailContext.seriesChapters` 由 `useDetailChapters` 跨图集连续切话，详情右栏随当前章 `workRowId` 懒拉对应图集元数据。

### 8. 本地 AI 自动标注与模型管理 API (`core/routes/ai_tagger.py`)

所有涉及单库创作者/作品的接口均严格携带 `source`（多库 `(source, id)` 联合寻址）；标注与模型下载任务通过隔离推理子进程低扰动执行，绝不阻塞主事件循环与 UI 交互。

#### 8.1 运行时、模型生命周期与文件夹标注任务 (`/api/ai-tag/*`)

| 方法与路径 | 请求体 / 查询参数 | 响应结构 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET /api/ai-tag/runtime` | 无 | `{"ai_venv_path", "ai_python", "ai_venv_ready", "models_dir", "hardware", "deps", "config", "profiles", "active_jobs_count", "downloads"}`（无 `ok` 字段） | 纯元数据校验 `numpy` 与唯一 `onnxruntime*` 变体是否就绪（主进程禁 `import onnxruntime`），探测 GPU/显存/CUDA 运行库、列出全部 `ModelProfile`、当前 `ai_tagging` 配置与在途下载 |
| `GET /api/ai-tag/deps/status` | 无 | `{"ok", "ready", "python_exists", "selected_backend", "recommended_backend", "installed", "cuda", "hardware", "options", "runtime_state", "task"}` | 探测 PC 可用硬件并构建 CPU / NVIDIA（CUDA）/ AMD（Windows DirectML）三选项状态与安装任务快照（`core/routes/ai_tagger_deps.py`） |
| `POST /api/ai-tag/deps/install` | `{"backend": "cpu"\|"nvidia"\|"amd", "force"?: bool}` | `202 {"ok", "task"}`；无对应硬件或非法参 `400`；任务互斥 `409` | 后台异步停止活跃标注与推理子进程后安装/切换对应依赖（NVIDIA 无系统 CUDA 时自动拉取 `onnxruntime-gpu[cuda,cudnn]`），完成后隔离子进程校验真实 Provider；进度经 WS `ai_deps_install_progress` 推送 |
| `POST /api/ai-tag/deps/cancel` | 无 | `{"ok", "task"}` | 取消进行中的依赖安装/卸载任务并终止子进程树 |
| `POST /api/ai-tag/deps/uninstall` | 无 | `202 {"ok", "task"}`；任务互斥 `409` | 停止活跃标注与推理子进程后卸载 `onnxruntime*`、托管 `nvidia-*-cu*` 与 `numpy` |
| `POST /api/ai-tag/deps/select-backend` | `{"backend": "auto"\|"cpu"\|"nvidia"\|"amd"}` | `{"ok", "hardware_backend"}`；硬件或依赖未就绪 `400` | 切换 `ai_tagging.hardware_backend` 并通知推理子进程热重启 |
| `GET /api/ai-tag/models/coverage` | 无 | `{"active": {"active_wd_model"}, "global": {"total_works", "total_media", "tagged_works", "wd_models", "wd_model_precisions", "buckets"}, "profiles", "sources"}` | 汇总各 WD14 标注模型（含按 `(model_id, precision)` 聚合的 `wd_model_precisions` 与 `buckets`）在全库的覆盖统计 |
| `POST /api/ai-tag/models/download` | `{"model_id", "force"?}` | `202 {"ok", "download": {...}}`；未知模型 `404` | 后台原子下载 ONNX 模型文件，进度经 WS `ai_model_download_progress` 推送 |
| `POST /api/ai-tag/models/download/cancel` | `{"model_id"}` | `{"ok", "model_id"}`；无在途任务 `404` | 取消在途模型下载任务 |
| `POST /api/ai-tag/models/switch` | 任意子集：`{"active_wd_model", "pacing_mode", "questionable_as_r18", "fp16_enabled"}`（模型字段需匹配对应 `family`、`fp16_enabled` 须为严格布尔值，否则 `400`） | `{"ok", "config"}` | 原子切换活跃模型与相关开关，`pacing_mode`/`fp16_enabled` 变更时同步至推理子进程，并广播 `ai_tagging_updated`（注：`pacing_mode` 仅作用于全库一键标注 `/api/ai-tag/library-job`，文件夹标注与新入库自动标注固定使用 `balanced` 语义） |
| `GET /api/ai-tag/folder-stats` | `?source&creator_id` | `{"source", "creator_id", "total_works", "total_media", "untagged_works", "upgradeable_works", "active_wd_model"}` | 查询指定画师/收藏夹的 AI 标注覆盖统计；`upgradeable_works` 与批标注 `wd_model != active` 口径一致（空 `wd_model` 亦视为待升级） |
| `POST /api/ai-tag/jobs` | `{"source", "creator_id", "work_ids"?, "enable_wd14"?, "enable_rating"?, "gallery_sampling"?: "adaptive"\|"sample_k"\|"all"\|"all_images"\|"cover_only", "sample_k"?: int\|null, "include_video_keyframes"?, "force_recompute"?, "batch_size"?}` | `202 {"ok", "job"}`；缺参或非法 `gallery_sampling` 返回 `400`；同文件夹互斥 `409 {"ok", "error", "active_job_id", "source", "creator_id"}` | 为单个文件夹启动低扰动批标注任务（禁止全库标注，固定使用 `balanced` pacing 语义，不受全局 `pacing_mode` 影响）；`gallery_sampling` 默认 `"adaptive"`（`"all"` 归一为 `"all_images"`），`sample_k` 省略时按图集页数自适应（`>60` 页取 7、其余取 5） |
| `GET /api/ai-tag/jobs` / `GET /api/ai-tag/jobs/{id}` | `?source&creator_id&limit&restore` / 无 | `{"jobs": [...]}`（`restore=1` 时返回恢复视图）/ `{"job"}`；不存在 `404` | 查询活动/历史标注任务列表或单任务实时进度 |
| `POST /api/ai-tag/jobs/{id}/cancel` | 无 | `{"ok", "job"}`；不存在 `404` | 协作式中止指定标注任务（已提交微批保留） |
| `POST /api/ai-tag/clear` | `{"source", "creator_id", "work_ids"?}` | `{"ok", "source", "creator_id", "cleared_work_ids", "cleared_work_count"}` | 清理指定文件夹或作品的 AI 标签与元数据（绝不触碰原站 `work_tags`），广播 `work_tags_updated(action="ai_cleared")` |
| `POST /api/ai-tag/thresholds/apply` | `{"general"?, "character"?, "refresh_fts"?: bool}`（亦可嵌套于 `tag_thresholds`） | `{"ok", "tag_thresholds", "fts_refresh_scheduled"}`；二者皆缺 `400` | 实时保存活跃展示阈值（0 GPU 重跑）并后台微批同步 `works_fts`，进度经 WS `ai_thresholds_fts_progress` 推送 |
| `POST /api/ai-tag/rating` | `{"source", "work_id", "rating_level", "locked"?: bool}` | `{"ok", "source", "work_id", "rating_level", "rating_locked", "updated_at"}` | 详情页人工修订并锁定作品分级（`rating_locked=1` 防止批标注覆盖） |
| `GET /api/ai-tag/library-stats` | 无 | `{"ok": true, "stats": {"total_images", "tagged_images", "pending_images", "percent", "active_wd_model", "failed_works_count"}, "job": {...}}`；服务未就绪 `503` | 方案 A 口径汇总全部分库待标注/已标注图片与视频关键帧统计、当前失败作品数 `failed_works_count` 及当前/最近全库任务快照（`core/routes/ai_tagger_library.py`） |
| `GET /api/ai-tag/library-failed` | `?limit=60&offset=0&source=`（`limit` 钳制至 `[1, 200]`，`offset >= 0`，`source` 可选按站点筛选） | `{"ok": true, "items": [{"source", "work_id", "work_external_id", "creator_id", "creator_name", "creator_handle", "title", "cover_rel_path", "cover_type", "cover_width", "cover_height", "cover_duration_ms", "media_count", "has_video", "is_favorite", "rating_level", "published_at", "crawled_at", "media_index", "is_gallery", "failed_media_count", "error_message", "failed_at"}], "total", "limit", "offset", "has_more", "available_sources"}`；服务未就绪 `503` | 跨分库基于部分索引 `idx_media_ai_state_wd_error` 分页查询当前 WD14 标注失败作品（自动排除回收站；`core/db/ai_tag_failures.py`） |
| `POST /api/ai-tag/library-job` | 无（或 `{}`） | `{"ok": true, "job", "stats"}`；互斥冲突 `409 {"ok": false, "error", "active_job_id"}`；服务未就绪 `503` | 启动单并发全库一键 AI 标注任务（含视频关键帧 `include_video_keyframes=True`；唯一生效全局 `ai_tagging.pacing_mode` 的场景，含视频批次上限 `VIDEO_BATCH_SIZE=4` / `max` 档 `VIDEO_MAX_MODE_BATCH_SIZE=8`），进度经 WS `ai_library_tag_progress` / `ai_library_tag_done` 推送 |
| `POST /api/ai-tag/library-job/cancel` | 无 | `{"ok": true, "job"}`；服务未就绪 `503` | 协作式中止当前全库 AI 标注任务（已提交微批保留） |
| `POST /api/ai-tag/models/purge` | `{"family": "wd", "model_id": str, "precision"?: "fp32"\|"fp16"\|null}` | `{"ok": true, "family", "model_id", "precision", "deleted_media", "affected_works"}`；非法 JSON/参数 `400`；与运行中标注或阈值刷新任务互斥 `409`；数据库未就绪 `503` | 全分库按 WD14 模型（及可选精度）安全删标，保护 `rating_locked=1` 并重聚合混页作品与 FTS；有变更时广播 `work_tags_updated(action="ai_model_purged")`（`core/routes/ai_tagger_library.py`） |
| `GET /api/ai-tag/ratings/recompute` | 无 | `{"ok": true, "job": AiRatingRecomputeState}`；服务未就绪 `503` | 查询当前/最近一次 0-GPU 内容分级重算任务状态快照（`job_id`、`status`: `"idle"\|"running"\|"done"\|"cancelled"\|"failed"`、`total_works`、`processed_works`、`updated_works`、`updated_media`、`locked_skipped`、`current_source`、`percent`、`started_at`、`finished_at`、`error`）（`core/routes/ai_tagger_library.py`） |
| `POST /api/ai-tag/ratings/recompute` | 无（或 `{}`） | `202 {"ok": true, "job": AiRatingRecomputeState}`；互斥冲突 `409 {"ok": false, "error": str, "active_job_id": str}`；服务未就绪 `503` | 启动单并发全库 0-GPU 内容分级微批重算（不覆盖 `rating_locked=1`，不降级 `r18g`，diff-only 写盘），进度经 WS `ai_rating_recompute_progress` / `ai_rating_recompute_done` 推送 |
| `POST /api/ai-tag/ratings/recompute/cancel` | 无（或 `{}`） | `{"ok": true, "job": AiRatingRecomputeState}`；服务未就绪 `503` | 协作式中止当前 0-GPU 内容分级重算任务（已提交微批保留） |

---

## 二、搜索表达式契约 (`parse_search_query` / `core/db/search_expr.py`)

支持完整布尔表达式与括号分组，优先级为 `(...)` > `NOT` / `-` > `AND`（空格隐式 `AND`）> `OR`；全部原子条件均可参与 `OR`、括号分组与否定。**严格零降级**：语法错误（未闭合引号/括号、空括号、悬空运算符）或非法日期/枚举值均不回退为自由词，直接返回空结果。

| 语法 | 示例 | 语义与约束 |
| :--- | :--- | :--- |
| `#标签` | `#オリジナル`、`#"very long hair"`、`"#very long hair"` | **严格精确**标签过滤（保留多语词典与内置译名精确双向扩展，禁止子串/前缀/中缀模糊匹配）；含空格标签需用双引号包裹 |
| `@作者` | `@example_user`、`@123456` | 显式按作者/画师 `handle` 或 `display_name` 过滤 |
| `source:*` | `source:pixiv`、`site:twitter`、`-source:ehentai` | 按站点精确过滤（大小写不敏感），多库查询自动按三值逻辑剪枝分库；与外部上下文 `source` 冲突时取交集返回空 |
| `date:*` / `after:*` / `before:*` | `date:2025`、`date:2025-01..2025-06`、`date:>=2025-06-01`、`after:2025-01-01`、`before:2026-01-01` | 按本地时区 `published_at`（且 `published_at > 0`）范围过滤；支持 `YYYY` / `YYYY-MM` / `YYYY-MM-DD`、区间 `..` 与 `>` / `>=` / `<` / `<=` |
| `type:*` | `type:video` / `type:image` / `type:gif` / `type:live_images` / `type:text` | 按媒体类型过滤（亦兼容 `media:*`、`is:*` 及别名 `photo`→`image`、`live`→`live_images`）；非法值直接返回空 |
| `is:fav` | `is:fav` / `is:favorite` / `is:liked` | 仅检索已收藏作品 |
| `rating:*` | `rating:all_ages` / `rating:r15` / `rating:r18` / `rating:r18g` / `rating:unrated` | 按 `work_ai_summary.rating_level` 精确筛选作品内容分级（`unrated` 匹配尚未分级的作品） |
| 布尔组合与否定 | `(#a OR #b) AND #c`、`(#a OR #b) #c`、`-#r18`、`NOT type:video`、`-(#a OR #b)` | 任意原子条件与分组均支持 `AND`/`OR`/`NOT`/`-` 组合，否定直接下推至 SQL 走索引 |
| 自由关键词 | `星空`、`书库 OR 星空`、`"long phrase"` | 同时匹配 `work_id_str`、`title`、`content_text`、`tags_text`、`author_text`、`creator_text`、`alt_text` 与全命名空间标签表（含 `artist` / `cosplayer` / `group` 标签及按活跃阈值联合查询的 `ai_work_tags`；1~2 字短词走 `works_fts_short` 并辅以 `creators` / `works.author_*` 兜底） |

---

## 三、WebSocket 实时同步协议 (`ws://127.0.0.1:<ws_port>`)

连接成功后服务端立即下发 `connected` 握手包；所有已连接窗口共享同一套实时广播流：

| `type` | `plugin_id` | `data` 核心载荷 | 前端消费行为 |
| :--- | :--- | :--- | :--- |
| `connected` | — | `{"scan_state", "plugins"}` | 后端已实现下发；当前前端 `useRealtimeSync.ts` 未消费该事件 |
| `pong` | — | — | 后端已实现 `{"type": "ping"}` 心跳响应；当前前端 `useRealtimeSync.ts` 未主动发送 `ping` |
| `plugin_status` | 有 | `PluginStatus` 对象（含 `active_task`、`queue`、`queue_size`、`readiness`、`verification: {required, url, message, reason, supports_cookie_sync} \| null`） | 实时更新工作台指标、运行状态、单目标排队队列、就绪态与人机验证暂停横幅 |
| `plugin_queue_halted` | 有 | `{"dropped": int, "reason": str}` | 认证失效或浏览器断连触发队列熔断清空剩余任务时，向用户弹出单次告警 Toast |
| `plugin_log` | 有 | `{"time", "level", "message"}` | 追加插件彩色终端日志（保留最近 1000 条） |
| `scan_progress` | — | `{"scanning": bool, "stage": str}` | 更新设置页扫描按钮禁用与状态 |
| `scan_complete` | — | `{"results": [...], "summary": SummaryCounts}` | 刷新总览统计并弹出同步完成 Toast |
| `library_updated` | 可选 | `SummaryCounts` 或 `{}` | 爬虫 `works_batch` / `file_saved` 入库时后端按 1.5s 首尾节流推送，任务自然结束或手动停止时立即推送最终 `SummaryCounts`；前端带 2.2s 最大等待上限防抖刷新总览、`creatorsTree` 及全部视图（图库、文件夹、收藏夹/搜索流与插件配置页预览） |
| `creator_updated` | 有 | `{"creator_id", "handle"}` | 防抖刷新画师树与图库 |
| `favorite_toggled` | — | `{"id", "source", "work_id", "is_favorite", "favorited_at", "favorite_count"}` | 跨窗口即时同步所有视图（大图/图库/流/文件夹）红心状态与收藏总数 |
| `work_deleted` | — | `{"id", "source", "deleted_work_id", "removed_disk_files", "trashed"?: bool}` | 从打开的大图列表与图库缓存中即时移除该项，并触发总览刷新 |
| `trash_updated` | — | `{"action": "trashed"\|"restored"\|"purged"\|"folder_trashed"\|"folders_restored"\|"purged_folders", "trash_count": int, "purged_items"?: [{"id": int, "source": str}], "purged_work_ids"?: int[], "purged_folders"?: [{"id": int, "source": str, "creator_id": int}], ...}` | 跨窗口即时同步侧栏回收站角标计数、刷新回收站与总览视图，并按 `(source, id)` 精确失效受影响的回收站返回详情挂起上下文（`purged` 下发 `purged_items` 以防跨库 ID 冲突） |
| `work_moved` | — | `{"source", "work_ids": int[], "from_creator_ids": int[], "to_creator_id": int \| null, "to_creator_name": str, "queued_count": int}`（爬虫远端同步触发时由 `event_processor.py` 附带 `plugin_id` 广播变体载荷，含 `to_creator_ids`、`moved_count`、`remote_sync`，无 `to_creator_name`/`queued_count`） | 跨窗口即时失效相关图集缓存、从源收藏夹大图上下文移除已移走作品并刷新总览与侧栏树 |
| `work_online_updated` | — | `{"id", "source", "work_id", "extra_metadata": object, "metrics"?: object, "stats_extra"?: object}`（含 `online_unfavorited` / `metrics_synced_at` / `stats_extra`） | 前端 `useRealtimeSync.ts` 失效对应图集缓存，并经 `composables/detail/useWorkOnlineSync.ts` 原地同步已打开详情页 `extra_metadata` 与互动指标 |
| `series_autolink_progress` / `series_autolink_done` | — | 任务状态 `{"job_id", "source", "creator_id", "status", "done_buckets", "total_buckets", "linked_series", "linked_works", ...}`（已脱敏，不含 `api_key`） | 更新文件夹页进度胶囊；完成时弹出结果摘要 |
| `series_updated` | — | `{"source", "action", "series_id"?, "creator_id"?}` | 失效系列展平缓存并 `refreshTick++` 刷新折叠列表/图库预览（多窗一致） |
| `plugin_updated` | — | 完整 `PluginItem` | 同步更新工作台插件配置与 Cookie 登录态显示 |
| `preferences_updated` | — | `AppSettings["preferences"]` | 跨窗口即时同步主题（含透明背景）、背景透明度、透明效果、透明背景颜色、字体大小、动效、自启动、静默启动与 Cats 插件排序等偏好配置 |
| `theme_changed` | — | `ThemeConfig`（顶层另附单调递增 `version: int`） | 跨窗口即时同步四层 Token 主题配置（预设、种子色、明暗极性、背景不透明度与高级 Token 覆写），前端按 `version` 忽略乱序旧包并重新执行 `applyTheme()` |
| `plugins_global_updated` | — | 脱敏后的 `AppSettings["plugins_global"]` | 跨窗口即时同步 Cats 插件全局配置（隐藏侧栏插件、全局媒体库根目录、Chrome 调试地址/省流默认策略、网络默认参数与全局语言模型配置） |
| `cdp_hub_status` | — | `CdpHubStatus`（`connected`/`connection_count`/`active_clients_count`/`connections`） | 实时同步 `CDPHub` 浏览器复用连接状态至 CATS 全局配置「插件管理」页 |
| `update_available` | — | `UpdateStatus` | 检测到远程新提交时同步所有窗口状态，并在搜索框右侧弹出「更新」按钮 |
| `overview_snapshot` | — | `{"summary", "creators_tree", "initial_gallery"}` | 冷启动快照返回后，后台实时校对完成时无感更新总览与图库首页；若新 WS 客户端建连时实时快照已就绪，服务端在 `connected` 后立即补发一次，消除建连竞态 |
| `hunt_session_updated` | `"hunter"` | `{"action": "created"\|"updated"\|"deleted", "session"?: HuntSessionItem, "session_id"?: str}` | 跨窗口同步哈基米会话列表、标签策略与运行态 |
| `hunt_mascot_state` | `"hunter"` | `{"session_id": str, "mascot_state": str, "cooldown_sec"?: number}` | 驱动对应会话的 Rive 8 态舞台（`waiting`/`starting`/`hunting`/`paused`/`aborted`/`caught`/`finished`/`chewing_gum`）与侧边栏状态灯 |
| `hunt_chat_delta` | `"hunter"` | `{"session_id": str, "message_id": str, "delta": str}` | 按 `session_id` 精确路由至对应哈基米对话流气泡 |
| `hunt_candidate_added` | `"hunter"` | `{"session_id": str, "candidate": HuntCandidateItem}` | 新抓取候选落盘暂存后实时推送至对应会话左栏单图审核舞台与底部胶片缩略图带 |
| `ai_tag_progress` | — | `{"job_id", "source", "creator_id", "stage", "done", "total", "failed", "status", ...}`（500ms~1s 节流合并） | 实时更新画师文件夹顶部标注进度气泡与按钮状态，零高频抖动 |
| `ai_tag_done` | — | `{"job_id", "source", "creator_id", "status": "completed"\|"cancelled"\|"failed", "done", "total", "failed", "error"?}` | 收起进度气泡、刷新文件夹标注统计并弹出结果摘要 Toast |
| `ai_library_tag_progress` | — | `{"job_id", "status", "total_images", "tagged_images", "pending_images", "processed_in_run", "failed_in_run", "percent", "speed_ips", "current_source", "started_at", "updated_at", "error"}`（>=250ms 节流，起止必发） | 实时更新全库一键 AI 标注进度条、覆盖率与滑动窗口速度（张/秒） |
| `ai_library_tag_done` | — | 同 `ai_library_tag_progress` 载荷（`status` 为 `completed`\|`cancelled`\|`failed`） | 收起全库标注运行态、刷新全库统计与结果提示 |
| `work_tags_updated` | — | `{"source"?, "creator_id"?, "work_ids"?: int[], "action"?: "batch_tagged"\|"ai_cleared"\|"rating_updated"\|"ai_model_purged", "family"?, "model_id"?, "precision"?, "deleted_media"?, "affected_works"?}` | 局部刷新详情页标签/分级与画师文件夹统计（`ai_model_purged` 跨库删标时附统计字段，不含 `source`/`work_ids`），绝不粗暴整页重建瀑布流 |
| `ai_model_download_progress` | — | `{"model_id", "status", "downloaded_bytes", "total_bytes", "percent", "error"?}` | 实时更新设置页 ONNX 模型下载进度条与就绪态 |
| `ai_deps_install_progress` | — | `{"task_id", "action": "install"\|"uninstall", "target_backend", "status", "stage_label", "error", "started_at", "updated_at", "logs": string[]}`（>=250ms 节流，终态必发） | 实时同步设置页本地 AI 推理依赖安装/切换/卸载进度与脱敏日志 |
| `ai_thresholds_fts_progress` | — | `{"status": "running"\|"done", "done", "total"}` | 后端 `ThresholdFtsRefresher` 按批推送 `status="running"` 并在正常结束（含空库）时推送终态 `status="done"`；前端 `useRealtimeSync.ts` 经 `useAiTagging.ts` 在设置页阈值卡片展示后台 FTS 轻量重建进度与完成态 |
| `ai_tagging_updated` | — | `{"config": AppSettings["ai_tagging"]}` | 跨窗口即时同步 `ai_tagging` 配置变更（活跃模型、pacing 档位与推理环境 `.venv` 路径） |
| `ai_rating_recompute_progress` | — | 顶层平铺 `{"type": "ai_rating_recompute_progress", ...AiRatingRecomputeState}`（>=250ms 节流 + 切库必发） | 实时同步 0-GPU 全库内容分级重算进度、`locked_skipped` 与当前分库 |
| `ai_rating_recompute_done` | — | 顶层平铺 `{"type": "ai_rating_recompute_done", ...AiRatingRecomputeState}`（终态 `done`\|`cancelled`\|`failed`） | 通知重算结束，刷新分级统计与视图（有 `updated_works > 0` 时后端触发快照刷新） |
| `plugin_title_translate_progress` | — | `JobState` 快照（`job_type="translate_existing_titles"`，`>=250ms` 节流，报错经 `redact_llm_secrets` 脱敏） | 派发 `phanes:plugin-job-update` 自定义事件，原地更新插件配置页 `PluginActionJobRow` 进度条与计数 |
| `plugin_title_translate_done` | — | `JobState` 终态快照（`status` 为 `completed`\|`cancelled`\|`failed`，`error` 经 `redact_llm_secrets` 脱敏） | 派发 `phanes:plugin-job-update` 通知任务结束；`updated_works > 0` 时失效对应 `source` 系列缓存与 `galleryCache`、递增 `refreshTick` 并以 `bumpTick=false` 调度总览刷新 |
