# 数据库表结构 / JSON 配置 / 媒体命名契约

> **对应实现**：[core/db/](../../core/db/)、[core/app_config.py](../../core/app_config.py)、[core/tag_dict.py](../../core/tag_dict.py)、[core/thumbs/](../../core/thumbs/)、[plugins/twitter/spider.py](../../plugins/twitter/spider.py)、[plugins/pixiv/spider.py](../../plugins/pixiv/spider.py)、[plugins/ehentai/spider.py](../../plugins/ehentai/spider.py)、[plugins/douyin/spider.py](../../plugins/douyin/spider.py)、[plugins/jmcomic/spider.py](../../plugins/jmcomic/spider.py)、[plugins/bilibili/spider.py](../../plugins/bilibili/spider.py)

---

## 一、分库隔离 SQLite 数据库契约

### 1. 物理分库与连接 PRAGMA
- **分库路径**：每个插件独占一份 SQLite 数据库，互不共用：
  - `plugins/twitter/data/twitter.db`
  - `plugins/pixiv/data/pixiv.db`
  - `plugins/ehentai/data/ehentai.db`
  - `plugins/douyin/data/douyin.db`（配套离线取消收藏/移动收藏夹待办队列 `plugins/douyin/data/pending_unfavorite.json` 与 `pending_move_favorite.json`，原子 `.tmp` → `os.replace` 落盘，下次爬取前优先通过当前生效通道——接口模式 API 或已连接 Chrome——清空）
  - `plugins/hunter/data/hunter.db`（仅存放用户确认「收编」的正式作品，结构与上述主库一致；正式落盘目录默认 `PhanesDBDB/hunter/hunter_<site>/`，可由 `paths.library_path` 覆盖；创作者显示名为纯站点名如 `PIXIV` / `DANBOORU`，不写入 `works.content_text` 与 `media_files.alt_text`，历史存量由 `tools/migrations/016_hunter_strip_prefix_and_alt.py` 备份并幂等清洗）
  - **内置本地文件夹分库（`source = "local"`）**：`data/local.db`（沿用主库 Schema v15 `PRAGMA user_version = 15`，由 `MultiSourceDatabaseHub` 自动挂载，独立于插件目录）。每条本地文件夹对应 `creators` 一行（`handle = "local_<blake2b_8B(normcase(abs_path))>"`、`group_name = "本地文件夹"`、`group_type = "local_folder"`）；与插件分库仅存相对路径不同，`local.db` 的 `creators.folder_rel_path`、`works.cover_rel_path`、`media_files.rel_path` 统一存储正斜杠规范化绝对路径（`_join_library_path()` 检测 `os.path.isabs()` 原样直返），支持跨盘符任意目录挂载；移除本地文件夹仅删除 `local.db` 记录与 FTS 索引（`core/db/scanner_local.py:remove_local_folder_from_db`），**严禁删除磁盘文件**。
  - **哈基米会话与暂存独立库**：`plugins/hunter/data/hunter_sessions.db`（WAL 模式，`hunt_sessions` / `hunt_messages` / `hunt_candidates` 三表），配合暂存目录 `plugins/hunter/data/staging/<session_id>/` 与内存按站点热度排序池（待审池固定上限 `30`），与 `core/db/schema.py`（`PRAGMA user_version = 14`）完全物理隔离，确保暂存/丢弃的候选作品零污染主图库。
  - `plugins/jmcomic/data/jmcomic.db`（沿用主库 Schema `PRAGMA user_version = 17`；每个账号收藏夹 `handle = "fav_{fid}"` 与 `本地收藏` `handle = "local_favorites"` 均作为 `group_type = "favorites"` 创作者，每部本子为 1 条多图 `work`，整本全部章节与页按连续 `media_index` 写入 `media_files`，章节与追更完成态存 `works.extra_metadata_json`）
  - `plugins/bilibili/data/library.db`（沿用主库 Schema `PRAGMA user_version = 17`，未做 Schema 升级；配套独立持久化 Web 设备指纹 `plugins/bilibili/data/web_device.json`，与账号 Cookies 及 `config.json` 严格解耦，原子 `.tmp` → `os.replace` 落盘；视频伴随封面、分 P 弹幕/字幕、热评与扩展指标路径索引均存 `works.extra_metadata_json`）
- **强制连接 PRAGMA**：
  - `journal_mode = WAL`
  - `synchronous = NORMAL`
  - `foreign_keys = ON`
  - `temp_store = MEMORY`
  - `cache_size = -64000`
  - `mmap_size = 268435456` (256 MB 内存映射 I/O)
  - `timeout = 30.0`
- **Schema 版本门控**：当前 `CURRENT_SCHEMA_VERSION = 17`（定义于 `core/db/helpers.py`，存储在 `PRAGMA user_version`；通用视频伴随资产与 Bilibili 插件零 DB Schema 变更），版本已最新时跳过启动全量 DDL 检查；跨库联邦 `MultiSourceDatabaseHub` 使用 4 线程 `ThreadPoolExecutor` 并发查询（含 `list_creators_tree`、`query_gallery_creators`、`query_works_stream`、`query_search_suggestions`）。数据库**仅存储媒体库内的相对路径**（`creators.folder_rel_path`、`works.cover_rel_path`、`media_files.rel_path`），运行时由各分库绑定的当前生效媒体库根目录（自定义 `paths.library_path` 或默认 `PhanesDBDB/<id>`）实时拼接完整路径，修改媒体库路径后即时清空内存路径 LRU 缓存无缝切换（旧库由 `tools/migrations/021_relative_media_paths_and_default_dir.py` 备份并移除三张表的冗余 `library_root` 列，由 `tools/migrations/023_drop_searchable_and_enriched_indexes.py` 备份并移除 `works.searchable` 列与无用索引，由 `tools/migrations/027_recycle_bin.py` 备份并升级回收站 Schema v9，由 `029_work_series.py` 升级多话系列 Schema v10，由 `030_local_ai_tagging.py` 升级本地 AI 标注 Schema v11，由 `031_remove_siglip_and_vector_indexes.py` 备份并清理 SigLIP 2/向量索引升级至 Schema v12，由 `035_ai_wd_precision.py` 备份并为 `media_ai_state` 补 `wd_precision` 列、回填历史 `wd_done=1` 为 `'fp32'` 并建联合索引升级至 Schema v13，由 `039_trash_folders.py` 为 `creators` 补 `trashed_at` 列、`idx_creators_trashed` 索引并新增 `trash_folders` 表升级至 Schema v14，由 `040_ai_media_error.py` 为 `media_ai_state` 补 `wd_error` / `wd_error_at` 列及部分索引 `idx_media_ai_state_wd_error` 升级至 Schema v15，由 `042_creator_latest_timestamps.py` 备份并为 `creators` 补 `latest_published_at` / `latest_crawled_at` 列、回填历史未删作品最大时间戳并新增 4 条排序索引升级至 Schema v16）。

### 2. 核心表结构 (`SCHEMA_SQL` + 迁移索引)

#### `creators`（创作者 / 画师 / EH 收藏夹节点）
| 列名 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 库内自增 ID（跨库查询须配合 `source` 使用） |
| `source` | `TEXT NOT NULL` | `"twitter"` / `"pixiv"` / `"ehentai"` / `"douyin"` / `"hunter"` / `"jmcomic"` / `"bilibili"` / `"local"` |
| `external_id` | `TEXT NOT NULL DEFAULT ''` | 平台原始数字 ID（如 Pixiv UID / EH GID） |
| `handle` | `TEXT NOT NULL COLLATE NOCASE` | 账号标识（`UNIQUE(source, handle)`） |
| `display_name` | `TEXT NOT NULL DEFAULT ''` | 显示名或图集标题 |
| `bio` / `external_urls_json` | `TEXT` | 个人简介与展开外链列表 JSON |
| `avatar_url` / `avatar_rel_path` / `banner_url` / `banner_rel_path` | `TEXT` | 头像与头图地址及本地缓存名 |
| `followers_count` / `following_count` | `INTEGER` | 粉丝与关注数 |
| `media_count` / `work_count` / `photo_count` / `video_count` / `total_bytes` | `INTEGER` | 汇总统计 |
| `latest_published_at` / `latest_crawled_at` | `INTEGER NOT NULL DEFAULT 0` | 该创作者未删作品（`trashed_at = 0`）最大发布时间戳与最大入库时间戳（Schema v16，由 `core/db/creator_stats.py` 统一维护并由迁移 `042_creator_latest_timestamps.py` 回填） |
| `folder_rel_path` | `TEXT` | 画师/收藏夹在本地媒体库下的相对目录（完整路径运行时动态拼接当前生效 `library_path`） |
| `group_name` / `group_type` / `favcat` / `favcat_name` | `TEXT` / `INTEGER` | 收藏夹分组元信息：EHentai 收藏夹编号与名称（`handle = "favcat_{favcat}"`，两级树直接展示 `Favorites N`）；JMComic 账号收藏夹（`handle = "fav_{fid}"`, `external_id = "{fid}"`）与 `本地收藏`（`handle = "local_favorites"`）均记 `group_type = "favorites"` |
| `raw_profile_json` / `updated_at` | `TEXT` / `INTEGER` | 原始档案与更新时间戳 |
| `trashed_at` | `INTEGER NOT NULL DEFAULT 0` | 文件夹回收站软删除时间戳（`0` 为正常状态，`>0` 为已移入回收站，索引 `idx_creators_trashed`） |

#### `works`（作品 / 推文 / EH 多图图集）
| 列名 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 库内作品自增 ID |
| `source` / `work_id` / `creator_id` | `TEXT` / `INTEGER` | `UNIQUE(source, creator_id, work_id)` |
| `source_url` | `TEXT` | 原始网页链接 |
| `author_external_id` / `author_handle` / `author_name` / `author_avatar_url` | `TEXT` | 原作者信息（兼容 Likes 收藏他人作品） |
| `title` / `content_text` / `expanded_urls_json` / `lang` | `TEXT` | 标题、正文、展开外链与语言 |
| `reply_count` / `retweet_count` / `like_count` / `bookmark_count` / `view_count` | `INTEGER` | 互动指标 |
| `is_retweet` / `quoted_work_id` / `is_sensitive` | `INTEGER` / `TEXT` | 转推/引用/敏感标记 |
| `is_favorite` / `favorited_at` | `INTEGER` | 整条推文/图集级收藏状态与收藏时间 |
| `published_at` / `crawled_at` | `INTEGER` | 真实发布时间戳（绝不用文件 mtime 伪造）与入库时间戳 |
| `media_count` / `has_video` / `cover_*` | `INTEGER` / `TEXT` | 封面缓存字段（路径、类型、宽高、时长、字节数） |
| `tags_json` / `extra_metadata_json` | `TEXT` | 标签与平台扩展 JSON |
| `trashed_at` | `INTEGER` | 回收站软删除时间戳（`0` 为正常状态，`>0` 为已移入回收站） |

#### `media_files` / `tags` / `work_tags` / `works_fts`
- **`media_files`**：`work_id`（外键级联删除）、`media_index`（`UNIQUE(work_id, media_index)`）、`rel_path`（仅存相对路径，运行时动态拼接插件生效媒体库根目录）、`original_url`、`media_type` (`image|video|gif`，严格按物理容器契约归一化：所有视频容器扩展名——如 `.mp4`/`.mov`/`.webm` 及 Twitter `animated_gif` 实际 `.mp4`——统一落库为 `'video'`，仅真 `.gif` 图像为 `'gif'`；历史脏库由 `tools/migrations/041_fix_video_container_media_type.py` 备份并幂等修复 `media_files.media_type`、`works.has_video/cover_type` 与 `creators.photo_count/video_count`，不变更 `PRAGMA user_version = 15`)、`width`、`height`、`duration_ms`、`bitrate`、`file_size`、`file_mtime`、`alt_text`。
- **`tags`**：`name COLLATE NOCASE`、`translated_name`（多语段以 `" / "` 拼接）、`namespace`（`UNIQUE(namespace, name)`）。
- **`work_tags`**：`(work_id, tag_id)` 联合主键，外键级联删除。
- **`works_fts`**：`FTS5(work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text, tokenize='trigram')`。
- **`works_fts_short`**：`FTS5(grams, tokenize='unicode61', detail=none)`，为 1~2 字符短词（去重 1-gram / 2-gram）提供 O(log N) 倒排索引检索，彻底消除冷启动全表 `LIKE` 扫描（由 `tools/migrations/002_optimize_search_indexes.py` 自动为旧库补建）。
  - **全字段与全命名空间索引检索规则**（已取消原 Option A 屏蔽）：`_sync_work_fts()` 与 `fts_batch` 写入 `tags_text` 与 `works_fts_short` 时包含 `author_text`、`creator_text` 及全部标签命名空间（含 `artist` / `cosplayer` / `group`）；`_match_single_free_token()` 对 `>=3` 字符走 `works_fts` 全字段匹配，对 1~2 字符短词走 `works_fts_short`（非标准字符回退 `LIKE`）并辅以 `creators` / `works.author_*` 兜底匹配存量未重建索引的库；同时直查 `tags` 与按活跃阈值过滤的 `ai_work_tags`（不排除 `artist` / `cosplayer` / `group`）。
- **`work_blacklist`**：分库隔离的作品黑名单表，字段 `id`、`source`、`work_id`、`creator_handle`、`reason`、`created_at`（`UNIQUE(source, work_id)`），由 `tools/migrations/014_work_blacklist.py` 为旧库备份并幂等补建。
- **`trash_items`**：分库隔离的回收站表，字段 `id`、`source`、`work_row_id`（`UNIQUE`，外键级联 `works(id)`）、`work_id`、`action_type` (`delete|blacklist|unfavorite`)、`group_key`（多收藏夹联动组键）、`action_payload_json`、`trashed_at`、`expires_at`（默认 30 天），由 `tools/migrations/027_recycle_bin.py` 为旧库备份并升级至 Schema v9。
- **`trash_folders`**：分库隔离的文件夹回收站表（Schema v14，迁移 `039_trash_folders.py`，访问层 `core/db/trash_folder_ops.py`），字段含 `id`、`source`、`creator_id`（`UNIQUE`，外键级联 `creators(id)`）、`handle`、`display_name`、`folder_rel_path`、`trashed_rel_path`、`group_type`、`favcat`、`is_likes_folder`、`online_unfavorite`、`config_restore_json`、`work_count`/`media_count`/`photo_count`/`video_count`/`total_bytes`、`cover_work_row_id`/`cover_rel_path`、`trashed_at`、`expires_at`（默认 30 天）；软删除时将原文件夹同盘原子隔离至媒体库根目录下 `.phanes_trash/`（`TRASH_DIR_NAME = ".phanes_trash"`，零数据拷贝），配合 `creators.trashed_at` 实现无损还原与彻底清理。

#### 关键索引清单
- `idx_work_blacklist_source_workid(source, work_id)`
- `idx_creators_trashed`（`creators(trashed_at)`，过滤已软删创作者文件夹）
- `idx_trash_folders_expires(expires_at ASC)`、`idx_trash_folders_trashed(trashed_at DESC, id DESC)`
- `idx_trash_items_expires(expires_at ASC)`、`idx_trash_items_trashed(trashed_at DESC, id DESC)`、`idx_trash_items_group(group_key) WHERE group_key != ''`、`idx_works_trashed(trashed_at DESC, id DESC) WHERE trashed_at > 0`
- `idx_creators_source_works(source, work_count DESC)`、`idx_creators_source_pub(source, latest_published_at DESC, work_count DESC)`、`idx_creators_source_crawled(source, latest_crawled_at DESC, work_count DESC)`、`idx_creators_source_group(source, group_name COLLATE NOCASE)`
- `idx_works_creator_pub(creator_id, published_at DESC, id DESC)`、`idx_works_creator_pub_active(creator_id, published_at DESC, id DESC) WHERE trashed_at = 0`、`idx_works_creator_crawled(creator_id, crawled_at DESC)`、`idx_works_creator_crawled_active(creator_id, crawled_at DESC) WHERE trashed_at = 0`、`idx_works_creator_workid(creator_id, work_id ASC, id ASC)`、`idx_works_creator_likes(creator_id, like_count DESC, published_at DESC)`
- `idx_works_fav_pub(is_favorite, published_at DESC, id DESC)`、`idx_works_source_workid(source, work_id)`
- `idx_works_pub(published_at DESC, id DESC)`、`idx_works_author(author_handle COLLATE NOCASE)`
- `idx_media_rel_path(rel_path)`、`idx_work_tags_tag(tag_id, work_id)`
- **部分覆盖索引**（加速冷启动收藏统计与 alt_text 检索）：
  - `idx_works_source_fav ON works(source, work_id) WHERE is_favorite = 1 AND trashed_at = 0`
  - `idx_media_alt_nonempty ON media_files(work_id, alt_text) WHERE alt_text != ''`
- **全局总览净值去重与副本红心继承**：`core/db/queries_gallery.py:get_summary_counts()` 对 `works` 按 `(source, work_id)` 逻辑去重汇总全库净作品数、媒体数、图片/视频数与净占用字节数（配合写锁 + `PRAGMA data_version` 轻量内存聚合缓存，零磁盘 `stat` 扫描）；单个创作者/收藏夹节点的 `work_count` / `total_bytes` 仍保持该文件夹自身完整计数；爬虫入库 (`core/db/ingest.py`) 与扫盘 (`core/db/scanner_standard.py` / `scanner_nested_gallery.py`) 新增同 `(source, work_id)` 副本行时自动继承既有未删行的 `is_favorite` 与 `favorited_at`。
- **多话系列（Schema v10，迁移 `tools/migrations/029_work_series.py`，访问层 `core/db/series_ops.py`）**：纯分库逻辑关联，不移动磁盘目录，仅限同 `source` + 同 `creator_id`：
  - `work_series(id, source, creator_id, title, origin 'llm'|'manual', is_locked, created_at, updated_at)`，索引 `idx_work_series_creator(creator_id, updated_at DESC)`；
  - `work_series_items(series_id, work_id UNIQUE, sort_order, chapter_label, added_at)`，`UNIQUE(work_id)` 保证单本图集至多属一个系列，索引 `idx_work_series_items_series_order`；
  - `work_series_exclusions(creator_id, work_id_a < work_id_b, reason, created_at)`：人工拆分/解散写入的「非同系列」负样本，AI 关联前硬阻断（索引 `idx_work_series_exclusions_creator(creator_id)`）；
  - 单话软删/永久删除/跨夹移动经 `prune_works_from_series` 剥离，剩余 < 2 本自动解散；人工建组/改名/调序置 `is_locked = 1`，AI 不覆盖；
  - 展平章节：`get_series_detail` 按 `sort_order` 展开每本图集内部子章节，章节 `key = w{work_row_id}::{sub_dir|single}`，每章保留底层 `work_row_id`，缩略图/原图接口零改动直通。
- **本地 AI 自动标注与分级元数据（Schema v17，迁移 `030_local_ai_tagging.py` + `031_remove_siglip_and_vector_indexes.py` + `035_ai_wd_precision.py` + `040_ai_media_error.py` + `043_remove_face_detection.py`，访问层 `core/db/ai_tag_ops.py` / `core/db/ai_tag_failures.py` / `core/db/ai_tag_purge.py`）**：严格遵守**标签零污染**（AI 标签独占 `ai_*` 表，绝不写入原站 `work_tags`）与**存宽用严**（宽阈值落库保留 `score`，读时按活跃阈值过滤，滑块调阈值 0 GPU 重跑）：
  - `media_ai_state(media_id PRIMARY KEY FK->media_files, work_id FK->works, wd_done, wd_model, wd_precision, wd14_rating_json, rating_level, rating_scores_json, wd_error, wd_error_at, updated_at)`：按媒体记录 WD14 标注（含推理精度 `wd_precision`：`''`/`'fp32'`/`'fp16'`，`035_ai_wd_precision.py` 幂等补列并将历史 `wd_done=1` 行回填为 `'fp32'`、`wd_done=0` 保持 `''`；含失败原因与时间戳 `wd_error`/`wd_error_at`，`040_ai_media_error.py` 幂等补列并建部分索引 `idx_media_ai_state_wd_error(wd_error_at DESC, work_id) WHERE wd_error != ''`，WD14 重试成功或删标时自动清零；索引 `idx_media_ai_state_work(work_id)`、`idx_media_ai_state_wd_model_precision(wd_model, wd_precision)`、`idx_media_ai_state_wd_error`）；
  - `ai_work_tags(work_id FK->works, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at, PRIMARY KEY(work_id, tag_name, tag_source))`：作品级 AI 标签与置信度（索引 `idx_ai_work_tags_tag_score(tag_name COLLATE NOCASE, score DESC, work_id)`、`idx_ai_work_tags_vocab_cover(tag_name COLLATE NOCASE, score DESC, work_id, namespace)` [迁移 `038_ai_work_tags_vocab_index`，供 AI 词库聚合走覆盖索引免回表与 `TEMP B-TREE`]、`idx_ai_work_tags_work(work_id, score DESC)`）；
  - `ai_media_tags(media_id FK->media_files, work_id FK->works, tag_name, score, PRIMARY KEY(media_id, tag_name))`：单页/子媒体粒度 AI 标签（索引 `idx_ai_media_tags_work_tag(work_id, tag_name)`）；
  - `work_ai_summary(work_id PRIMARY KEY FK->works, rating_level, rating_locked, tagged_media_count, updated_at)`：作品级冗余聚合与人工分级锁（`rating_locked = 1` 时批标注绝不覆盖人工分级；索引 `idx_work_ai_summary_rating(rating_level, work_id)`、`idx_work_ai_summary_rating_work(rating_level, work_id)`）。

---

## 二、JSON 配置文件契约

### 1. `data/app_settings.json`（GUI 全局配置与状态，默认模板 `core/default_app_settings.json`）
- **`preferences`**：`theme` (`"dark"|"light"|"system"`, 默认 `"dark"`)、`bg_opacity` (`float`, `0.0..1.0`, 默认 `1.0`)、`transparency_mode` (`"clear"|"blur"`, 默认 `"clear"`)、`accent_color` (`#RRGGBB`, 默认 `"#f07197"`)、`ui_layout` (`"spatial"|"classic"`, 默认 `"spatial"`)、`mind_map_panel_height` (`int`, `320..1200`, 默认 `840`（原基准 `560px` 的 150%），沉浸空间分组列表面板高度，运行时再按可用视口高度安全钳制，非数值/布尔/NaN/越界读写时回落默认或钳制)、`mind_map_scrim_opacity` (`float`, `0.0..0.95`, 默认 `0.72`，沉浸空间左侧分组蒙版暗度，纯暗度遮罩无模糊，同时作用于「分组」展开态与文件夹停靠态左侧站点列表，非数值/布尔/NaN/越界读写时回落默认或钳制)、`folder_cluster_zoom` (`float`, `0.6..1.8`, 默认 `1.0`，沉浸空间图库文件夹聚簇缩放倍率，由 `Ctrl/Meta + 滚轮` 或触控板捏合触发并防抖持久化，界面不显示缩放数值，非数值/布尔/NaN/Inf/越界读写时回落默认或钳制)、`folder_cluster_wide_canvas` (`bool`, 默认 `false`，沉浸空间图库聚簇宽屏铺开画布开关，关闭保持默认 `1440px` 居中边距，开启取消宽度上限并贴近视口边缘展开；`core/app_config.py` 严格布尔归一化，非 `bool` 值读写时回落 `false`)、`spatial_rail` (`{rows: 1..6 默认 3, row_gap: 0..64 默认 10, col_gap: 0..64 默认 10, padding_top: 0..160 默认 16 (旧 favorites 顶 18×0.9), padding_bottom: 0..160 默认 11 (旧底 12×0.9), padding_left: 0..240 默认 97 (旧 ambient 88×1.1), padding_right: 0..240 默认 97 (旧 ambient 88×1.1), mosaic_edge_padding: 0..160 默认 36 (主页收藏自由拼图聚簇离舞台边缘距离), layout_mode: "interlocked"|"separated" 默认 "interlocked"}`，沉浸空间横向图片网格排列偏好)、`wallpaper` (`{enabled, mode: "aurora"|"media"|"none", media_path, media_kind: "image"|"video", dim_opacity: 0.0..0.92 (仅深色模式生效，浅色模式不叠加暗化遮罩并保留已存值), blur_px: 0..40, playback_rate: 0.25..2.0, muted, pause_when_hidden, home_favorites_opacity: 0.0..1.0 (默认 0.88，沉浸空间主页收藏夹展示视图所有组件——标题栏、加载/空状态、拼图缩略图、媒体/系列角标与收藏按钮——的不透明度，深浅色模式及壁纸开关状态均生效，悬停时恢复 1.0；界面「主页收藏夹透明度」按 1 - home_favorites_opacity 展示与编辑，0% 为完全不透明、100% 为完全透明), home_favorites_edges: ("top"|"bottom"|"left"|"right")[] (默认 [] 表示居中四边不规则聚簇；非空时按 top/bottom/left/right 去重并规范排序，贴边直边对齐且内侧呈两端宽/高、中间收窄/变矮的协调内凹轮廓，拐角与三/四边按互不重叠子区排布并严守作品原比例), home_favorites_edge_span: 0.25..0.65 (默认 0.42，仅在 home_favorites_edges 非空时生效，调节贴边区域最大宽/高占舞台比例；对边同时启用时每侧自动按 min(0.45, span * 0.72) 留出中央安全走廊)}`)、`long_video` (`{volume: 0.0..1.0 默认 0.85, muted: false, playback_rate: 0.5|0.75|1.0|1.25|1.5|1.75|2.0 默认 1.0, loop: false, danmaku_enabled: true, danmaku_opacity: 0.2..1.0 默认 0.85, danmaku_font_size: 14..32 默认 22, danmaku_area: 0.25|0.5|0.75|1.0 默认 0.5, danmaku_speed: 0.75..1.5 默认 1.0, danmaku_block_top: false, danmaku_block_bottom: false, danmaku_block_scroll: false, danmaku_block_color: false, subtitle_enabled: true, subtitle_preferred_lan: "zh-CN" (须匹配 ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$), edge_nav_enabled: false (长视频播放页左右两侧 20% 区域点击切换上下作品开关，默认关闭，开启后恢复边缘热区点击切换)}`，由 `core/app_config.py:normalize_long_video_config` 统一安全钳制与回退)、`font_scale` (`float`, 默认 `1.0`, 预设 `1.0|1.12|1.25|1.4`)、`info_visibility` (`"detailed"|"compact"`, 默认 `"detailed"`，界面可见信息密度，精简模式隐藏大部分常驻介绍文案，非枚举值读写时回落 `"detailed"`)、`enable_animations_and_tooltips` (`bool`)、`restore_last_session` (`bool`)、`detail_strip_mode` (`bool`, 默认 `false`，大图页条漫滚动阅读，仅图集 `workFolderMode` 生效；非 bool 值读写时回落 `false`)、`hide_search_dock_model_switcher` (`bool`, 默认 `false`，隐藏沉浸空间底部搜索框模型快切按钮，不清空已保存的 `plugins_global.nl_search`)、`teen_mode` (`bool`, 默认 `false`，青少年模式；仅允许严格 bool，其余类型读写时回落 `false`；开启后强制将 `content_filter_ratings` 收敛为 `["all_ages"]`，**严格排除 `r15`**、`r18`、`r18g` 及所有无摘要/空值/`unrated` 未标注作品)、`content_filter_ratings` (`string[]`, 默认 `["all_ages", "r15", "r18", "r18g", "unrated"]`，通用 5 级内容过滤允许集合；按规范顺序去重并保留显式空数组 `[]`，非法/非数组值回落全 5 项；全选 5 项时运行时允许集合为 `None` 零额外 SQL 开销；不含 `unrated` 时走 `EXISTS`/`INNER JOIN` 白名单谓词，含 `unrated` 且非全选时走 `NOT EXISTS`/空值放行排除谓词；`POST /api/settings` 保证双向原子一致性：显式 `teen_mode=true` 强制收敛 `["all_ages"]`，提交非 `["all_ages"]` 的 `content_filter_ratings` 且未显式传 `teen_mode=true` 时自动置 `teen_mode=false`；统一谓词模块 `core/db/rating_filter.py`；存量配置由 `tools/migrations/034_teen_mode_default.py` 备份并幂等补齐/收敛)、`justified_target_row_height` (`int`, 默认 `247`)、`auto_start` (`bool`)、`silent_start` (`bool`)、`thumbs_cache_max_mb` (`int`, 默认 `1536`，单文件缩略图缓存上限 MB，`0` 表示不限制)、`cats_plugin_order` (`string[]`, 默认 `[]`，左侧 Cats 插件列表自定义拖拽排序 ID 数组，空数组表示按默认发现顺序展示)。
- **`plugins_global`**：Cats 插件全局默认配置（方案 A：单插件显式配置优先，留空 `""`/`null` 自动继承全局）：
  - `hidden_plugins` (`string[]`, 默认 `[]`，从左侧 Cats 导航树隐藏的插件 ID 列表，不影响已入库作品与画师浏览)
  - `paths.library_root` (`string`, 默认 `""`，全局默认媒体库根目录；设置后未自定义 `paths.library_path` 的插件自动落盘至 `<library_root>/<plugin_id>`)
  - `chrome`：`chrome_debug_addr` (`"127.0.0.1:9222"`)、`chrome_profile` (`""`，空串表示自动使用当前活动窗口，非空仅落盘 Chrome Profile 目录名如 `"Default"` / `"Profile 2"`，绝不落盘邮箱或昵称)、`stub_browser_images` (`true`)、`block_browser_videos` (`true`)
  - `network`：`concurrency_per_host` (`6`, `1..32`)、`connect_timeout` (`10.0`, `2..60`)、`read_timeout` (`30.0`, `5..180`)、`retry_times` (`3`, `0..10`)、`use_system_proxy` (`bool`, 默认 `true`，代理地址留空时是否跟随系统/环境变量代理，关闭则强制直连)、`proxy` (`string|null`, 默认 `null`，显式填写时优先使用并设 `trust_env=false`)
  - `llm`：`api_base` (`"https://api.openai.com/v1"`)、`api_key` (`""`，`secret_text` 后端脱敏保存，HTTP/WS 下发占位符 `••••••••`，保存原样占位符自动保留磁盘真值)、`model` (`"gpt-4o-mini"`)、`timeout_sec` (`45`, `10..180`)、`reasoning_effort` (`"off"|"low"|"medium"|"high"|"max"`, 默认 `"low"`；`"off"` 映射 `thinking: {type: "disabled"}`，`"low"|"medium"|"high"|"max"` 映射 `thinking: {type: "enabled"}` + `reasoning_effort`，空值或非法值一律回退 `"low"`，绝不省略思考参数；上游 HTTP 400/422 时自动剥离降级重试)、`use_system_proxy` (`bool`, 默认 `true`，独立于 `network` 代理控制远端 LLM 是否跟随系统代理；本机回环始终强制直连)、`proxy` (`string|null`, 默认 `null`，仅作用于远端 LLM)；仅承担全局配置项供插件复用（方案 A：`llm`/`vlm` 区块留空/`null` 自动回退）
  - `nl_search`：AI 自然语言搜图专用模型覆盖配置（位于「Cats 全局配置 → 搜索模型」子页，默认全字段留空/`null` 自动继承 `plugins_global.llm`）：`api_base` (`""`)、`api_key` (`""`，`secret_text` 同样脱敏为 `••••••••`；当 `api_base` 显式指向与 `llm.api_base` 不同的地址时绝不继承全局 `llm.api_key` 防远端凭据泄露)、`model` (`""`)、`timeout_sec` (`int|null`, `5..180`)、`reasoning_effort` (`""|"off"|"low"|"medium"|"high"|"max"`，空串表示跟随全局 `plugins_global.llm.reasoning_effort`)、`use_system_proxy` (`bool|null`)、`proxy` (`string|null`)、`extra_body` (`""`，可选 JSON 对象字符串透传至请求体顶层，如 `{"enable_thinking": false}`)
  - 历史插件 `config.json` 中等于旧默认值的可继承字段由 `tools/migrations/025_plugins_global_inheritance.py` 备份后转为 `""`/`null`，用户自定义覆盖原样保留。
- **`storage`**：`db_path`、`thumbs_db_path` (`data/thumbs_cache.db`)、`thumbs_dir` (`data/thumbs`，旧版兼容)、`avatars_dir` (`data/avatars`，旧版兼容)。
- **`ai_tagging`**：本地 ONNX 自动标注全局配置（定义于 `core/app_config.py`）：
  - `ai_venv_path` (`".venv"`，本地 AI 推理子进程使用的 Python 虚拟环境路径，默认与主环境统一复用项目根 `.venv`；若旧配置遗留 `".ai_venv"` 且本地无该目录则自动回退 `.venv`，缺省再回退当前 `sys.executable`)、`models_dir` (`"data/ai_models"`，ONNX 模型目录)、`pacing_mode` (`"eco"|"balanced"|"fast"|"max"`, 默认 `"balanced"`，控制批间让步时长与推理吞吐档位；`max` 为 0ms 让步、绕过 `ui_busy` 并启用动态 batch 推理；**仅对现有图库一键标注 `/api/ai-tag/library-job` 生效，文件夹标注与新入库自动标注固定使用 `balanced` 语义**)
  - `active_wd_model` (默认 `"wd-eva02-large-v3"`)
  - `tag_language` (`"zh"|"en"`, 默认 `"zh"`，AI 标签展示语言偏好)、`auto_tag_on_ingest` (`bool`, 默认 `false`，新入库作品全部媒体落盘校验完成后是否自动触发后台 AI 标注)
  - `tag_thresholds` (`{"general": 0.45, "character": 0.85}`，展示与 FTS 同步活跃阈值，与落库宽门槛解耦)、`questionable_as_r18` (`bool`, 默认 `false`)、`fp16_enabled` (`bool`, 默认 `false`，仅允许严格 bool；开启且非 CPU 后端时经 `core/tagger/engines/fp16_convert.py` 白名单转写 `*.fp16.onnx` 并通过 3 探针校验后启用，失败或运行时异常/非有限值自动回退 FP32)
  - **自适应图集抽样、二轮补扫与全量标签聚合**（`core/tagger/gallery_strategy.py`）：`gallery_sampling` 支持 `"adaptive"|"sample_k"|"all"|"all_images"|"cover_only"`（默认 `"adaptive"`，`"all"` 归一为 `"all_images"`）。非图集作品与 `all_images` 全量图片标注并分张存入 `ai_media_tags`；图集作品（`work_as_folder=true`）首轮：`≤6` 页全扫，`>6` 页取封面 + 剔除第 2/3 页与末 2 页后中段均匀抽 `sample_k`（未传时 `>60` 页取 7、其余取 5）；`"adaptive"` 模式下若首轮最高页分级 `< r18` 且分级下限 `< r18`，自动触发二轮补扫（`select_adaptive_followup_pages`，优先从中后段未扫页再均匀抽最多 `extra_k=8` 张）。多页聚合（`aggregate_wd14_tags_for_work`）对图集作品（`work_as_folder=true`）**保留全部已扫页聚合 WD14 标签（无 60 条上限截断）**，非图集作品仍按 `score` 降序截断至 `max_work_tags=60`。
  - **三层 R18 标签规则与站点 `manifest.rating_hints` 分级下限**（`core/tagger/engines/rating.py`、`core/tagger/gallery_strategy.py`）：Layer 1 显式排除表 `R18_EXCLUDED_TAGS`（优先于一切规则阻断遮挡/良性误报如 `no_nipples`/`covered_nipples`/`hands_in_opposite_sleeves`）；Layer 2 经词典核验的确定性精确标签集 `R18_EXACT_TAGS`；Layer 3 按 `[_\-\s]+` 词边界切分的英文词元 `R18_EN_TOKENS`（禁短词根裸子串匹配）与无歧义中文子串 `R18_ZH_SUBSTRINGS`（仅英文标签未命中 Layer 1 时生效）。单作品最终分级结合站点 `manifest.rating_hints`（`default_min_rating` + 按 `extra_metadata.category` 匹配的 `category_overrides`）与原站无置信度标签计算分级下限（`evaluate_work_rating_floor`），经 `apply_rating_floor` 严格**只升不降**（`r18g > r18 > r15 > all_ages`）。
- **`local_library`**：内置本地文件夹图库配置（默认 `{folders: [], excluded_auto_folders: []}`，定义于 `core/default_app_settings.json`，经 `core/db/scanner_local.py:normalize_local_library_config` 规范分隔符并大小写无关去重）：
  - `folders` (`string[]`)：用户手动添加的本地目录绝对路径列表（不可与任意插件占用目录重合或嵌套）；
  - `excluded_auto_folders` (`string[]`)：用户在生效媒体库根目录（`plugins_global.paths.library_root` 或默认 `PhanesDBDB/`）下显式移除的自动发现一级子目录列表；`discover_local_folders` 自动发现时排除隐藏目录、符号链接/NTFS 联接、所有插件占用目录（`is_plugin_occupied_dir`）及本排除列表，移除仅清 `data/local.db` 记录不删磁盘文件。
- **`ui_state`**：`active_view` (`"gallery"|"favorites"|"trash"|"cats_global"|"cat"|"hunter_session"|"artist"|"work_folder"|"settings"|"search"`)、`active_plugin_id`、`active_creator_id`、`active_creator_source`、`active_work_id`、`active_work_source`、`work_folder_sort_by` (`"page_asc"|"page_desc"`)、`active_hunter_session_id`、`sidebar_collapsed`、`sidebar_width`、`cats_expanded`、`hunter_expanded`、`artists_expanded`、`expanded_artist_sources`、`expanded_artist_groups`、`gallery_source` (`string`, 默认 `""` 表示「全部」，经 `_normalize_ui_state` 执行 `strip().lower()` 持久化沉浸空间图库选中的站点数据源；数据源卸载时前端仅内存回退且不覆盖磁盘值)、`gallery_sort_by` (`"published_desc"|"crawled_desc"|"works_desc"|"name_asc"`, 默认 `"works_desc"`；读写经归一化将旧值 `"updated_desc"` 映射为 `"crawled_desc"`、未知值回退 `"works_desc"`)、`favorites_sort_by`、`favorites_media_type`、`artist_sort_by`、`artist_media_type`、`search_sort_by`、`search_media_type`、`sort_by`（旧字段兼容）、`filter_media_type`（旧字段兼容）、`window {x, y, width, height, maximized}`。

### 2. `data/config/theme.json`（全局主题 Token 配置，`core/theme_config.py`）
```json
{
  "version": 1,
  "preset": "dark",
  "seed": { "accent": "#f07197", "neutral": "#15161a", "mode": "dark" },
  "overrides": {},
  "appBgOpacity": 1.0
}
```
- **仅落盘「种子 + 覆盖差异」**：不落盘派生结果；内置预设收敛为三态 `dark` / `light` / `system`（深色对齐中性深炭黑 `#15161a` + 柔和玫粉 `#f07197`；非弹窗组件纯透明无边框，弹窗/设置页使用 `--dialog-*` 语义 Token）；仅包含颜色与透明度配置，不含任何个人敏感信息（红线 4）。
- **原子持久化与故障恢复**：写入前先将当前有效 `theme.json` 原子备份为 `theme.json.bak`（不使用 `shutil.copy*`），再写 `.tmp` 并 `os.replace` 替换主文件（红线 5）；读取时若主文件损坏或 `version` 高于当前支持版本，自动回退 `theme.json.bak` 并最终回退默认预设；废弃旧预设 ID 直接干净切换至新版 `dark` 体系；`overrides` 中非法色值逐项丢弃不阻断启动。
- **旧配置迁移**：`tools/migrations/028_theme_tokens_config.py` 将旧版 `preferences.{theme, accent_color, bg_opacity}` 幂等迁移至 `data/config/theme.json`；`tools/migrations/032_spatial_ui_defaults.py` 为历史安装补全 `ui_layout`/`wallpaper`；`tools/migrations/033_theme_presets_three_state.py` 在备份 `data/config/theme.json` 后将所有已废弃旧预设干净切换至新版 `dark` 体系。

### 3. `data/bootstrap_snapshot.json`（冷启动首屏快照）
```json
{
  "version": 1,
  "gallery_sort_by": "works_desc",
  "summary": { "...": "SummaryCounts" },
  "creators_tree": { "twitter": [], "pixiv": [], "ehentai": [], "douyin": [], "hunter": [], "jmcomic": [], "bilibili": [], "local": [] },
  "initial_gallery": { "sort_by": "works_desc", "total": 0, "offset": 0, "limit": 20, "items": [] }
}
```

### 4. `data/nl_vocab_snapshot.json`（AI 搜图词库持久化快照）
```json
{
  "version": 1,
  "scopes": {
    "": {
      "ai_thresholds": [["general", 0.45], ["character", 0.85]],
      "vocab_mtime_ns": 0,
      "db_disk_sig": [["twitter", 123, 1796900000000000000, 0, 0]],
      "saved_at": 1796900000.0,
      "entries": [["tag_name", 42, "译名", "category"]]
    }
  }
}
```
- **紧凑结构与资源隔离**：按 `scope_key`（全局 `""` 或单源）保存紧凑四元组 `[name, count, zh, category]` 与 `ai_thresholds`/`vocab_mtime_ns`/`db_disk_sig`/`saved_at` 指纹（上限 `16` 个 scope）；内存条目 `TagVocabEntry` 采用 `slots=True` 降低驻留开销，并发聚合使用词库专属 `ThreadPoolExecutor`（随 `PhanesDBCoreServer.stop()` 调用 `vocab_index.close()` 幂等回收）。服务端基于 `snapshot_path` 所在目录派生 `nl_vocab_snapshot.json`，测试隔离场景绝不读写生产 `data/`。
- **跨重启 1s 零 SQL 水合与 SWR 策略**：常规启动 1s 后由 `_hydrate_nl_vocab_from_disk_safe()` 仅读该 JSON 完成内存水合（严格零 SQLite 查询与扫盘）；首次检索若 `ai_thresholds`、`vocab_mtime_ns` 与分库磁盘指纹（`.db` + `.db-wal`）精确命中则零 SQL 直返，若磁盘指纹已变更则先返回水合快照并后台 SWR 异步刷新，文件损坏或阈值失配自动回退 SQLite 冷建并修复落盘。
- **原子持久化**：先写同目录 `.tmp.<pid>.<tid>` 再 `os.replace` 原子替换主文件，异常时清理临时文件，严禁直覆目标文件。

### 5. `data/tag_translations.json`（持久化多语言标签词典）
```json
{
  "version": 1,
  "updated_at": 1796900000,
  "entries": {
    "触手": { "zh": "触手", "zh_tw": "觸手", "en": "tentacle", "romaji": "shokushu" }
  }
}
```
支持语言键：`zh`、`zh_tw`、`en`、`ko`、`romaji`。同语言多个候选以 `" / "` 去重拼接；通过文件 `mtime` 变更自动热重载。`core/tag_dict.py:TagTranslationDictionary` 亦按 `mtime` 懒加载融合 `plugins/hunter/data/tag_lexicon_cache.json` 双站词表。静态 Danbooru AI 标签词典资产统一存放于 `core/assets/ai_tags/`（`danbooru_zh_dict.json`、`tag_categories.json`、`zh_index.json`），由 `base` 层惰性单例 `core/tag_lexicon.py` 按需加载并提供中英互查与分类元数据解析。

### 6. 插件专属 `plugins/<id>/config.json` 与归一化规则
- **Twitter (`plugins/twitter/config.json`)**：
  - `run_mode` (`update|traverse`)、`paths {library_path (留空默认 PhanesDBDB/twitter), chrome_user_path, chrome_path}`、`targets {medias, media_types}`（`medias` 保存时由 `UniqueXidSet` / `_normalize_target_list` 自动剥离 `@` 和 URL 并去重；`media_types` 为按目标画师键记录的 `"all"|"image"|"video"` 筛选映射，由 Schema `item_filter` 驱动）、`auth {cookies (优先复用，兼容字符串/JSON 字典/JSON 列表), auth_info_1, auth_info_2, password (secret_text 脱敏，不 strip 首尾空格), totp_secret (secret_text 脱敏，Base32 TOTP), language ("en-US"|"ja-JP"|"zh-CN"|"zh-TW"), uid, account_name, account_status, cookie_updated_at}`（同步 Cookies 或抓取 Likes 时自动解析当前账号 `@screen_name`）、`browser {chrome_debug_addr, chrome_max_tabs, stub_browser_images, block_browser_videos, activate_tab_on_stall}`、`crawler {crawl_mode ("browser"|"api", 默认 "browser"；接口模式基于 `plugins/twitter/twifork/` 协议包直连 X 接口，支持 `ClientTransaction` 动态签名与 `curl_cffi` TLS 指纹伪装，遇挑战暂停发 verification_required 等待人工验证后 RESUME), api_impersonate ("chrome136"|"chrome124"|"", 默认 "chrome136"), auto_run_update_on_startup, crawl_likes, traverse_skip_likes, image_quality, tab_switch_delay, scroll_delay, ...}`（Medias 默认同时抓取图片与视频）、`downloader`。
- **Pixiv (`plugins/pixiv/config.json`)**：
  - `run_mode` (`update|traverse`)、`targets {artist_uids, crawl_my_bookmarks, crawl_private_bookmarks, crawl_following}`（`artist_uids` 保存时自动提取纯数字 UID 去重）、`paths {library_path (留空默认 PhanesDBDB/pixiv)}`、`auth {cookies, uid, account_name, account_status, cookie_updated_at}`、`browser {chrome_debug_addr}`、`crawler {auto_run_update_on_startup, ugoira_format ("mp4"|"gif"), update_stop_pages, illust_batch_size, api_delay, ...}`（爬到已存在图片默认自动补齐元数据入库）、`downloader`。
- **EHentai (`plugins/ehentai/config.json`)**：
  - `run_mode` (`update|traverse`)、`paths {library_path (留空默认 PhanesDBDB/ehentai)}`、`auth {cookies, member_id, has_exhentai, account_status, cookie_updated_at}`、`browser {chrome_debug_addr}`、`crawler {auto_run_update_on_startup, use_exhentai, use_gp_archive, image_quality, allow_quality_downgrade, favcats ([0..9]), html_concurrency, html_delay_min, html_delay_max, image_concurrency, max_nl_retries, translate_title_to_zh (bool, 默认 false，开启后新爬取入库时复用 core/llm/title_translator.py 将标题译为中文并追加清洗后的日文原名标签，保持磁盘目录原名不变；缓存于 plugins/ehentai/data/title_translation_cache.json)}`、`downloader`。
- **Douyin (`plugins/douyin/config.json`，默认模板 `plugins/douyin/default_config.json`)**：
  - `run_mode` (`update|traverse`)、`paths {library_path (留空默认 PhanesDBDB/douyin), chrome_user_path, chrome_path}`、`targets {creators}`（保存时由 `_normalize_douyin_target_list` 自动从抖音主页链接提取 `sec_user_id` 并去重）、`auth {uid, sec_uid, account_name, account_status, cookies (secret_textarea, mask_in_response=true，接口模式使用并支持从 Chrome 同步), cookie_updated_at}`、`browser {chrome_debug_addr, chrome_max_tabs, stub_browser_images, block_browser_videos, activate_tab_on_stall}`、`crawler {crawl_mode ("browser"|"api", 默认 "browser"；接口模式直接调用抖音 Web API，触发人机验证暂停发 verification_required 等待人工验证后 RESUME), api_delay (0.2..15.0, 默认 1.2), auto_run_update_on_startup, crawl_favorites, traverse_skip_favorites, crawl_uncategorized_favorites, disabled_collects_ids, known_collects, video_quality ("orig"|"1080p"|"720p"|"540p"), allow_quality_downgrade, image_quality ("orig"), tab_switch_delay, scroll_delay, artist_rest_every, update_stop_batches}`、`downloader {concurrency, concurrency_per_host, connect_timeout, read_timeout, retry_times, use_system_proxy (null 继承全局), proxy}`。
- **Hunter 哈基米 (`plugins/hunter/config.json`，默认模板 `plugins/hunter/default_config.json`)**：
  - `run_mode` (`"once"`)、`browser {chrome_debug_addr}`、`auth {cookies, account_name, danbooru_level, tag_query_limit, account_status}`（用于 Danbooru 浏览器 Cookies 同步）、`vlm {api_base, api_key (secret_text 脱敏), model, timeout_sec, use_system_proxy (null 继承全局 LLM), proxy}`（统一为单一对话模型配置项，默认留空/`null` 继承 `plugins_global.llm`，仅用于哈基米策略对话，不执行 VLM 视觉复审）、`downloader {use_system_proxy (null 继承全局网络), proxy}`（用于图源抓取、原图收编与登录校验）、`sources {enabled, pixiv_filter_ai, danbooru_username, danbooru_api_key (secret_text 脱敏), global_exclude_tags}`（Pixiv 图源默认启用全分级搜索）、`quality {min_short_edge, min_pixels, max_aspect_ratio, use_default_site_score}`、`runtime {write_session_tags}`（多会话并发不限）、`paths {library_path (留空默认 PhanesDBDB/hunter)}`（Rive 资产固定读取默认目录 `plugins/hunter/assets/`）。ONNX 视觉打分与 VLM 复审均已下线，待审池上限固定为 `30`，不开放配置项。
- **JMComic (`plugins/jmcomic/config.json`，默认模板 `plugins/jmcomic/default_config.json`)**：
  - `run_mode` (`update|traverse`)、`paths {library_path (留空默认 PhanesDBDB/jmcomic)}`、`targets {authors, albums}`（`albums` 保存时由 `core_hooks.normalize_config` / `resolve_album_targets` 自动从纯数字、`JM123456` 及镜像站 `/album/123456` 链接提取纯数字 `album_id` 并去重；`authors` 为作者全量去重目标列表）、`auth {username, password (secret_text 脱敏), cookies (可选 AVS, secret_textarea), account_status, account_name}`、`crawler {auto_run_update_on_startup, client_impl ("api"|"html"), crawl_favorites, traverse_skip_favorites, crawl_author_targets, crawl_local_targets, author_dedup_enabled, author_dedup_rule_enabled, author_prefer_uncensored, author_preferred_language, author_dedup_priority, author_exact_match, author_dedup_llm_enabled, author_dedup_llm_custom_prompt (截断上限 2000 字), disabled_collects_ids, known_collects, image_format ("webp"|"png"|"jpg"), webp_quality (60..100, 默认 95), gif_to_mp4 (默认 true), api_delay_min, api_delay_max, image_concurrency (1..16), translate_title_to_zh (bool, 默认 false，开启后新爬取入库时复用 core/llm/title_translator.py 将标题译为中文并追加清洗后的日文原名标签，保持磁盘目录原名不变；缓存于 plugins/jmcomic/data/title_translation_cache.json)}`、`network {api_domains, html_domains, use_system_proxy (null 继承全局), proxy, connect_timeout, read_timeout, retry_times}`（留空/`null` 自动继承全局 `plugins_global.network`）、`llm {api_base, api_key (secret_text 脱敏), model, timeout_sec, reasoning_effort, use_system_proxy (null 继承全局 LLM), proxy}`（`load_jmcomic_config` 启用 `resolve_global=True`，留空/`null` 自动继承 `plugins_global.llm`；本机回环地址 `127.0.0.1`/`localhost`/`::1` 允许空 Key 且强制直连绕过代理；`redact_secrets` 覆盖 `llm.api_key` 与 `Bearer` 凭证）。
  - **作者 LLM 去重原子缓存 (`plugins/jmcomic/data/llm_dedup_cache.json`)**：无 DB Schema 变更（同作者未上榜本地只读参考直接查询既有 `works` + `creators` 表中 `source='jmcomic' AND trashed_at=0` 记录，单次上限 `MAX_LOCAL_REFERENCES=200`）；正式爬取启用 LLM 时按 `sha256(prompt_version | author | model | policy(含 custom_prompt) | sorted_online | sorted_local_refs)` 缓存裁决（`reasoning_effort` 不计入指纹）并附带 `post_download_key`（保留项落盘后等价指纹，二次正式抓取 0 消耗命中），先写 `.tmp` 再 `os.replace` 原子落盘，上限 `MAX_CACHE_ENTRIES=300` 条按 `updated_at` 淘汰，文件损坏自动忽略重建；预演模式默认不自动写盘，但返回 `cache_payload` 供用户点击「保存至缓存」经 `save_author_dedup_cache` 动作按需原子写入。
- **Bilibili (`plugins/bilibili/config.json`，默认模板 `plugins/bilibili/default_config.json`)**：
  - `run_mode` (`update|traverse`)、`paths {library_path (留空默认 PhanesDBDB/bilibili)}`、`targets {creators}`（保存时由 `core_hooks.resolve_targets` 从 UP 主空间链接或纯数字 UID 提取去重）、`auth {uid, account_name, account_status, cookies (secret_textarea), cookie_updated_at}`、`crawler {auto_run_update_on_startup, crawl_favorites, traverse_skip_favorites, disabled_collects_ids, known_collects, download_danmaku, download_subtitles, download_comments, comments_max_pages (1..10, 默认 3), video_quality ("4k"|"1080p60"|"1080p+"|"1080p"|"720p"|"480p", 默认 "4k"), video_codec ("avc"|"hevc"|"av1", 默认 "avc"), allow_quality_downgrade, api_impersonate ("chrome136"|"chrome124"|"", 默认 "chrome136"), api_delay (0.2..15.0, 默认 1.0), update_stop_consecutive (1..50, 默认 5)}`、`downloader {concurrency (1..4, 默认 2), mux_concurrency (1..4, 默认 2), connect_timeout, read_timeout, retry_times, use_system_proxy (null 继承全局), proxy}`。

---

## 三、本地媒体目录、文件名与缓存命名契约

### 1. 通用文件系统规则
- **Windows 非法字符清洗**：`[\\/:*?"<>|\x00-\x1f]` 统一替换为 `"nya"`，去除首尾空格与 `.`，避开 Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1..9`/`LPT1..9`）。
- **原子写入、硬链接复用与暂存晋升**：下载先落盘 `*.part` 再 `os.replace`；统一由 `core/plugin_sdk.py` 提供三类原语（`tools/lint_arch.py` 的 `no-raw-file-copy` AST 门禁阻断 `core/` 与 `plugins/` 裸调 `shutil.copy*`）：
  - 单文件复用：`atomic_link_or_copy(src, dst, *, overwrite=False)`（同盘优先 `os.link` 硬链接，`samefile` 幂等跳过且自动修复 0 字节残文件，`overwrite=True` 时经 `.link.tmp` + `os.replace` 覆盖截断残文件，跨盘回退 `.part` + `os.replace`；`core/db/move_fs.py:atomic_copy_file()` 直接委托）；
  - 目录树复用：`atomic_link_or_copy_tree(src_dir, dst_dir, *, skip_temp=True)`（严禁 NTFS Junction/Symlink，逐层惰性建目录 + 叶子文件硬链接，过滤 `.part`/`.tmp`/`.downloading`/隐藏/系统/0 字节文件，不建空壳目录，检测同盘自嵌套）；
  - 暂存晋升：`atomic_promote_file(src, dst)`（同盘 O(1) `os.replace`，跨盘回退 `.part` + `os.replace` 成功后删源，异常清理 `.part` 保源完好；用于 Hunter 暂存收编）。
- **历史存量硬链接去重工具**：独立运维 CLI `tools/dedup_hardlinks.py`（默认 `--dry-run` 只读演练，`--apply` 执行真实合并，支持 `--source` / `--plugin-root` / `--strict-hash`），只读扫描各插件分库内同 `(source, work_id, media_index)` 及 Sidecar 音频副本，经同盘/Inode/体积预检与默认 `5×64 KiB`（头+3中段+尾，≤320 KiB 文件等价全量逐字节对比；`--strict-hash` 可追加 1 MiB 流式全量 SHA-256）校验后，通过 `.deduplink.tmp` 临时硬链接 + `os.replace` 原子替换（绝不先删再连，绝不挂入冷启动路径）。
- **通用视频伴随资产 (`.sidecars/{work_id}/`) 与目录身份标记 (`.phanes_folder.json`)**：
  - 存储布局：由 `core/db/sidecars.py` 统一管理 `{creator_folder}/.sidecars/{work_id}/`，固定包含 `cover.{jpg|jpeg|png|webp}`、分 P 弹幕 `p{idx:03d}.danmaku.json`、分 P 字幕 `p{idx:03d}.sub.{lan}.json`（`lan` 须匹配 `^[A-Za-z0-9_-]{1,32}$`）与归档评论 `comments.json`；收藏夹目录可写 `.phanes_folder.json`（`{handle, external_id, display_name, group_type}`）辅助扫盘与同名夹身份识别。
  - `works.extra_metadata_json` 索引键（零 DB Schema 升级）：`cover {rel_path, width?, height?, file_size?}`、`parts[] [{index, cid?, title?, duration_ms?, danmaku_rel_path?, subtitles?: [{lan, lan_doc?, is_ai?, rel_path}]}]`、`comments {rel_path, total_count?, archived_count?, file_size?}`、`stats_extra`（`sanitize_stats_extra` 限制最多 16 个 `[a-z0-9_]{1,40}` 非负整数键）及 `total_duration_ms`。
  - 安全与多副本隔离：所有伴随路径经 `resolve_sidecar_abs_path` 与 `is_path_within_root` 严格限制在 `library_root` 内（自动兼容 `.phanes_trash/` 重映射），拒绝路径穿越与非法 `lan`；同 `(source, work_id)` 跨文件夹副本通过 `merge_sibling_video_sidecars_extra` 保留各自本地 `rel_path`、`width`/`height`/`file_size`（`_FILE_LOCAL_KEYS`）并共享元数据；跨夹迁移/删除经 `move_or_link_work_video_sidecars`、`is_work_sidecars_shared` 与 `remove_work_video_sidecars` 隔离执行并支持回滚；标准扫盘 `scanner_standard.py` 在 `supports_video_sidecars=true` 时保留磁盘稀疏分 P 序号（如缺失 `p0` 仅存 `p1`/`p2` 时保持 `media_index = 1, 2` 不重排为 `0, 1`），确保与 `p001.*` 伴随文件精确对齐。

### 2. 各站点目录与文件命名规则

| 站点 | 创作者 / 图集目录 | 媒体文件命名 | 特殊规则 |
| :--- | :--- | :--- | :--- |
| **Twitter / X** | `{username}({xid})/`（兼容旧版 `(@xid)(xid)/`） | `{entryId}-{index}.jpg` / `.mp4` | 根据目录末尾 `({xid})` 绑定创作者；支持 Snowflake `entryId` 反推精确发布时间；`animated_gif` 落盘 `.mp4` 时 `media_type` 统一记为 `'video'` |
| **Pixiv** | `{name}({uid})/` | 静态/多图：`{pid}_p{page}.{ext}`<br>Ugoira 动图：`{pid}.mp4`（或 `.gif`） | 内存 `PixivDedupIndex` 按 `pid` 查重；FFmpeg `-nostdin` 异步转码 MP4（并发上限 2） |
| **EHentai** | `{favcat}_{favcat_name}/{title}({gid})/` | `{page:0Nd}.{ext}`（`N >= 3` 按总页数自动补零） | 收藏夹变更时原子迁移目录并记录 `[MOVE]`；库内以收藏夹（`Favorites N`）为 `creator`、每本图集为 1 条多图 `work`（`work_id = gid`）、全部页码为 `media_files`（旧库由 `013_ehentai_favcat_multi_image.py` 自动备份并合并迁移）；`works.extra_metadata_json.download_completed` 持久化标记图集是否完整下载（增量模式 `update` 据此零打开跳过已完成图集，目录对账缺页时自动重置为 `false`，旧库由 `019_ehentai_download_completed.py` 备份并幂等回填） |
| **Douyin** | 收藏夹：`收藏夹/{收藏夹名称}/`（同名夹自动加 `({collects_id})` 防覆盖）<br>创作者：`{昵称}({sec_user_id})/` | 视觉媒体：`{aweme_id}-{index}.{mp4\|webp\|jpg}`<br>伴随音频 Sidecar：`{aweme_id}-audio.{mp3\|m4a}` | 覆盖常规视频 / 图文 / 图文视频（实况）/ 纯文字 4 类作品；`media_files` 仅记录视觉媒体，伴随音频路径与曲目信息存入 `works.extra_metadata_json.{post_type, audio}`（零 DB Schema 变更）；`delete_work` / `blacklist_works` 同步删除伴随音频，`scanner_standard` / `scanner_probe` 扫盘自动绑定或清理 Sidecar 音频 |
| **JMComic** | 单话：`{收藏夹名称\|本地收藏\|作者名称}/{本子名称}({album_id})/`<br>多话：`{收藏夹名称\|本地收藏\|作者名称}/{本子名称}({album_id})/{seq:03d}_{章节名}/` | 静态页：`{page:0Nd}.{webp\|png\|jpg}`（`N >= 3`）<br>GIF 动图：`{page:0Nd}.mp4`（FFmpeg 并发上限 2，无 FFmpeg 或关闭开关降级 `.gif`） | 采用通用 `nested_gallery` 可变深度扫盘（单话 2 级不建章节子目录，多话 3 级按前导序号自然排序）；**作者目录与收藏夹目录双边硬链接共存**（经 `atomic_link_or_copy_tree` 同盘零流量投影，物理磁盘仅占 1 份，多作者命中各自独立硬链接共存，多话连载先查远端追更再复用源侧首话目录名同构升级）；账号收藏夹改分类或「`本地收藏` → 账号收藏夹」原地 `[MOVE]` 迁移并按 `group_type='author'` 与 `author_dirs` 双重保护作者目录不被误迁；单侧进回收站互不连坐（取消账号收藏仅删收藏夹侧，作者侧文件完好）；章节结构与追更完成态存 `works.extra_metadata_json.{album_id, episode_count, update_date, download_completed, chapters[]}`，sibling 回填跳过归属私有键，删库重扫可从三级 `rel_path` 无损重建 `chapters[]`；标签按 `authors→artist`、`works→parody`、`actors→character`、`tags→""` 分命名空间入库 |
| **Bilibili** | 收藏夹：`收藏夹/{收藏夹名称}/`（同名夹自动加 `({media_id})` 并写 `.phanes_folder.json`）<br>UP 主：`{昵称}({mid})/` | 视频：`{bvid}-{media_index}.mp4`<br>伴随资产：`.sidecars/{bvid}/` (`cover.{ext}`, `p{idx:03d}.danmaku.json`, `p{idx:03d}.sub.{lan}.json`, `comments.json`) | 纯 Web API 抓取 + UPOS 节点优先筛选 + DASH 音视频分离下载（`.part` 断点续传校验强 ETag 与 `206`）后 FFmpeg `-c copy` 无损混流；支持跨夹与 UP/收藏夹同盘硬链接复用（含视频及 `.sidecars/{bvid}/` 伴随树）与稀疏分 P `media_index` 保留 |
| **Local 本地文件夹 (`local`)** | 用户手动挂载目录或媒体库根下自动发现的非插件子目录（任意盘符绝对路径） | 原样保留磁盘文件名（递归扫描图片/视频/GIF，跳过隐藏项、符号链接/NTFS 联接、`.part`/`.tmp`/`.downloading` 与 0 字节文件） | 内置数据源 `data/local.db`，库内以规范化绝对路径入库（`work_id = lf_<blake2b_10B(rel_sub.lower())>`）；自动发现排除全部插件占用目录；移除本地文件夹仅清理数据库记录，绝不修改或删除磁盘文件 |

### 3. 缩略图与头像单文件缓存 (`core/thumbs/`)
- **单文件容器**：`data/thumbs_cache.db`（WAL 模式、`PRAGMA auto_vacuum = INCREMENTAL`、`PRAGMA synchronous = NORMAL`、`PRAGMA temp_store = MEMORY`、`PRAGMA cache_size = -32000`、`PRAGMA mmap_size = 67108864`），表 `cache_entries(cache_key TEXT PRIMARY KEY, kind TEXT, data BLOB, size_bytes INTEGER, updated_at INTEGER, last_accessed_at INTEGER NOT NULL DEFAULT 0)` 及索引 `idx_cache_entries_kind(kind)`、`idx_cache_kind_accessed(kind, last_accessed_at ASC)`、`idx_cache_kind_size(kind, size_bytes)`。
- **缩略图键**：`cache_key = <blake2b_14B(normcase(abspath)|size|mtime|h{target_height})>`，`kind = 'thumb'`（WebP `method=1`, `quality=82`）。
- **头像键**：`cache_key = <source>_<blake2b_10B(source:handle)>`（或 `_cover` 封面裁切兜底），`kind = 'avatar'`。
- **LRU 自动淘汰**：命中缓存时以 1 小时节流窗口非阻塞刷新 `last_accessed_at`；当 `thumbs_cache_max_mb > 0` 且总容量超限时，每 100 次写入或后台预热结束后仅按最久未访问顺序淘汰 `kind = 'thumb'`（保留头像）至 85% 水位并执行 `PRAGMA incremental_vacuum(200)`。
- **旧版兼容与迁移**：读时兜底兼容旧 `data/thumbs/` 与 `data/avatars/`；通过 `tools/migrations/001_thumbs_to_db.py` 打包导入旧散文件，通过 `tools/migrations/003_thumbs_cache_lru.py` 为旧版缓存库幂等补齐 `last_accessed_at` 列与 LRU 索引，通过 `tools/migrations/008_thumbs_cache_size_index.py` 补建 `idx_cache_kind_size(kind, size_bytes)` 覆盖索引。

### 4. 插件默认配置模板、初次部署初始化与迁移备份生命周期
- 全局默认配置存放于 `core/default_app_settings.json`，各插件默认配置存放于各自目录 `plugins/<id>/default_config.json`（均提交至 Git，不含 Cookies 与个人路径）；`load_app_settings()` 与 `ManagedPlugin.load_config()` / `load_plugin_config()` 启动或读取时**不自动在磁盘生成**用户配置文件（`data/app_settings.json`、`plugins/<id>/config.json`），缺失时直接回退使用默认配置文件的值，存在用户配置时在内存中以默认配置为底深度合并补齐新字段；仅在用户主动保存配置或同步 Cookies 时原子落盘。
- **核心数据迁移备份 (`data/migration_backups/`)**：凡修改不可再生核心数据的迁移脚本，须通过 `tools/migrations/runner.py` 的 `create_migration_backup()` 备份至 `data/migration_backups/<时间戳>_<迁移名>/`（含 `manifest.json`，新增可选字段 `update_version` 与 `update_id` 标识所属更新批次，便于按更新版本聚合展示、单个删除与一键清理）。由普通启动维护管线 `core/server/lifecycle.py:_cleanup_expired_migration_backups_safe()` 与 `--autostart`/`--silent` 后台预热 `core/server/prewarm.py:run_background_prewarm()` 同享单次去重调用 `cleanup_expired_migration_backups(retention_days=7)`：首次运行写入 `first_healthy_run_at`，健康运行满 7 天后自动删除过期备份目录。
