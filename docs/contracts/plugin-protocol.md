# Cats 插件协议契约 (Core ↔ Plugins)

> **对应实现**：[core/plugin_manager/](../../core/plugin_manager/)、[core/ratelimit.py](../../core/ratelimit.py)、[core/plugin_sdk.py](../../core/plugin_sdk.py)、[core/cookie_sync/](../../core/cookie_sync/)、[core/creeper/](../../core/creeper/)  
> **当前已实现插件**：`twitter`、`pixiv`、`ehentai`、`hunter`、`douyin`、`jmcomic`、`bilibili`

---

## 一、插件目录结构与发现规则

`PluginManager` 扫描 `plugins/` 下所有一级子目录，凡包含 `manifest.json` 的目录即被动态挂载为 Cats 爬虫插件（按 `manifest.json` 声明的 `sort_order` 升序排列，默认 `100`，同权重按目录名升序排列）：

```text
plugins/<plugin_id>/
├── manifest.json          # 插件声明（必需）
├── default_config.json    # 插件默认配置模板（提交至 Git，读时回退基底）
├── config_schema.json     # 前端动态配置卡片 Schema（推荐）
├── config.json            # 插件专属运行时配置（用户保存或同步 Cookies 时落盘，不提交 Git）
├── core_hooks.py          # 可选：父进程包隔离惰性加载的站点协议 Hook（配置清洗/目标解析/Cookie 校验/取消收藏/收藏夹同步）
├── plugin_runner.py       # 独立子进程入口（默认入口名，可由 manifest.entry 覆盖）
├── spider.py / ...        # 站点解析与爬取逻辑
└── data/<source>.db       # 该插件专属隔离 SQLite 数据库
```

---

## 二、`manifest.json` 契约

| 字段 | 类型 | 必填 | 默认值 / 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `string` | 是 | 插件唯一标识（如 `"twitter"`、`"pixiv"`、`"ehentai"`、`"hunter"`、`"douyin"`、`"jmcomic"`、`"bilibili"`） |
| `source` | `string` | 否 | 数据源标识（默认同 `id`），决定 DB 路由与作品 `source` 字段 |
| `name` / `short_name` / `badge` | `string` | 是 | 侧栏与工作台显示名称、简称与徽标标识（文本如 `𝕏` / `🅿` / `EH` / `DY` / `JM`，或 `svg:<iconName>` 引用 `ui/src/icons.ts` 单色 SVG 图标，如 `svg:paw`） |
| `badge_tone` | `string` | 否 | 站点徽标语义角色枚举（仅允许 `"accent"` / `"info"` / `"warning"` / `"danger"` / `"purple"`，缺省 `"accent"`），由 UI 映射到对应 `--accent*` / `--status-*` Token；严禁写入字面量色 |
| `library_tree_label` | `string` | 否 | 左侧「所有画师」文件树中的来源分组显示名（缺省回退 `short_name` / `name`；如 `hunter` 插件 Cats 区为 `"哈基米"`、文件树区为 `"猎物"`） |
| `version` / `description` | `string` | 是 | 版本号与能力简介 |
| `entry` | `string` | 否 | 默认 `"plugin_runner.py"` |
| `hooks_module` | `string` | 否 | 父进程惰性加载的站点协议 Hook 文件名，默认 `"core_hooks.py"`（以 `plugins.<id>.<stem>` 命名空间包隔离导入，不修改 `sys.path`） |
| `config_file` / `default_config_file` / `schema_file` | `string` | 否 | 默认 `"config.json"` / `"default_config.json"` / `"config_schema.json"` |
| `db_file` | `string` | 否 | 默认 `"data/<source>.db"` |
| `library_path_key` | `string` | 否 | 配置中媒体库根目录的点分键名，默认 `"paths.library_path"` |
| `default_library_dir` | `string` | 否 | 当插件配置 `library_path_key` 与全局 `plugins_global.paths.library_root` 均留空时的默认库目录（相对于项目根目录，各插件统一配置为 `"PhanesDBDB/<id>"`），由 `core.plugin_sdk.resolve_plugin_library_path()` 按「插件自定义 → `<全局 library_root>/<id>` → `default_library_dir`」顺序统一解析 |
| `supports_single_creator_crawl` | `bool` | 否 | 是否支持单画师/单目标增量触发 |
| `supports_browser_probe` | `bool` | 否 | 是否需要后台被动探测 Chrome 调试端口（当前 `twitter` / `douyin` / `hunter` 为 `true`；`jmcomic` / `bilibili` 等纯接口插件为 `false`） |
| `supports_cookie_sync` | `bool` | 否 | 是否在配置页「账号与登录态」区块显示「更新 Cookies」按钮（当前 `twitter` / `pixiv` / `ehentai` / `douyin` / `hunter` / `bilibili` 支持；`jmcomic` 不使用 Chrome Cookies 同步） |
| `supports_collects_sync` | `bool` | 否 | 是否支持手动获取收藏夹分组列表（`POST /api/plugins/{id}/sync-collects`，当前 `douyin` 按模式经调试 Chrome 或接口模式 API、`jmcomic` 经账号 API 登录、`bilibili` 经 Web API 均为 `true`） |
| `supports_online_unfavorite` | `bool` | 否 | 是否支持在线取消收藏（`twitter` / `pixiv` / `ehentai` / `douyin` / `jmcomic` / `bilibili` 为 `true`，`hunter` 为 `false`）；供详情页实心上色书签、右键菜单与收藏文件夹按插件动态显隐 |
| `supports_move_favorite` | `bool` | 否 | 是否支持跨收藏夹分组移动作品（`ehentai` / `douyin` / `jmcomic` / `bilibili` 为 `true`，其余默认 `false`）；需配套实现 `list_favorite_folders` 与 `move_favorite_work` Hook |
| `supports_work_metrics_refresh` | `bool` | 否 | 是否支持详情页按需刷新互动计数与扩展指标（`pixiv` / `bilibili` 为 `true`，默认 `false`）；需配套实现 `fetch_work_metrics` Hook |
| `supports_video_sidecars` | `bool` | 否 | 是否启用通用视频伴随资产 `{creator_folder}/.sidecars/{work_id}/`（伴随封面缩略图优先、分 P 弹幕/字幕、评论归档、标准扫盘保留稀疏 `media_index` 槽位及总时长聚合；`bilibili` 为 `true`，默认 `false`） |
| `supports_long_video_ui` | `bool` | 否 | 是否默认启用详情页自适应长视频播放器（Canvas 2D 弹幕、外挂字幕、多 P 分集栏、简介折叠与懒加载热评；`bilibili` 为 `true`，默认 `false`） |
| `unfavorite_cascades_favorite_folders` | `bool` | 否 | 在线取消收藏入回收站/清除时是否联动同 `work_id` 全部收藏夹副本（`douyin` 为 `true`，默认 `false`） |
| `supports_subnav` | `bool` | 否 | 是否在侧栏 Cats 区展开二级导航树（`hunter` 为 `true`，默认 `false`） |
| `hide_generic_controls` | `bool` | 否 | 是否隐藏通用爬虫控制栏改用专用工作台视图（`hunter` 为 `true`，默认 `false`） |
| `work_as_folder` | `bool` | 否 | 点击该插件作品条目时是否视作进入“图集/多图文件夹”（`WorkFolderView`，支持单话直进页网格与多话章节→页两态钻取），并在删除或拉黑整本图集后按由深到浅顺序自动清理空章节/图集子目录（不误删收藏夹与媒体库根目录；当前 `ehentai` / `jmcomic` 为 `true`） |
| `sort_order` | `int` | 否 | 插件发现与展示排序权重，默认 `100`（当前 `twitter=0`、`pixiv=1`、`ehentai=2`、`hunter=3`、`douyin=4`、`jmcomic=5`、`bilibili=6`） |
| `work_noun` | `string` | 否 | 入库统计日志中使用的作品量词，默认 `"作品"`（如 `twitter` 为 `"推文"`、`ehentai` 为 `"图集页"`、`jmcomic` 为 `"漫画页"`） |
| `cookie_domains` | `string[]` | 否 | `supports_cookie_sync=true` 时提取的 Cookie 域名列表 |
| `scan_mode` | `string` | 否 | 本地库扫描策略：`"standard"`（默认）/ `"flat"`（Pixiv）/ `"two_level_gallery"`（EHentai 两级收藏夹图集目录）/ `"nested_gallery"`（通用 2/3 级单话/多话可变深度图集目录，当前 `jmcomic` 使用） |
| `id_timestamp_codec` | `string \| null` | 否 | 作品 ID 时间戳还原编解码器，默认 `null`（`twitter` 声明 `"snowflake"`） |
| `work_url_templates` | `object` | 否 | 扫盘/入库缺省外链拼接模板（如 `{"default": "https://x.com/{author_handle}/status/{work_id}"}` 或按 `video`/`note` 区分并声明 `"numeric_id_only": true`），默认 `{}` |
| `supports_sidecar_audio` | `bool` | 否 | 是否支持伴随音频对账与 `post_type` 细粒度筛选（`douyin` 为 `true`），默认 `false` |
| `work_moves_across_creators` | `bool` | 否 | 作品在收藏夹/目录间移动时是否原地迁移既有 `works.creator_id` 避免重复建行（`ehentai` / `jmcomic` 为 `true`），默认 `false` |
| `match_favorites_by_folder` | `bool` | 否 | 收藏夹型创作者是否按 `folder_rel_path` 反查复用既有记录并在空 `handles` 时按收藏夹类型查询（`douyin` / `jmcomic` / `bilibili` 为 `true`），默认 `false` |
| `favorites_subdir_name` | `string` | 否 | 标准扫盘下需要深入扫描二级收藏夹的子目录名（`douyin` / `bilibili` 为 `"收藏夹"`），默认 `""` |
| `gallery_order_by_favcat` | `bool` | 否 | 图库列表、目录树与空 `handles` 查询是否按 `favcat >= 0` 升序排列、跨源查询无截断拉取并注入 `favcat_<n>` 索引键（`ehentai` 为 `true`），默认 `false` |
| `skip_eager_dimension_probe` | `bool` | 否 | 启动后台补齐时是否跳过该库主动全量尺寸探测（`pixiv=true`） |
| `rating_hints` | `object` | 否 | 站点内容分级下限声明（`{"default_min_rating"?: "all_ages"\|"r15"\|"r18"\|"r18g", "category_overrides"?: Record<string, string\|null>}`，当前 `ehentai` / `jmcomic` 声明），供 `core/tagger/gallery_strategy.py:evaluate_work_rating_floor` 结合作品 `extra_metadata.category` 计算只升不降的分级下限 |
| `urls` | `object` | 否 | 前端声明式外链模板配置（`creator_url`、`favorites_url`、`work_url`、`work_url_by_kind`、`author_url`、`author_id_field`、`author_numeric_only`、`author_reject_numeric`、`prefer_creator_external_url`、`author_tag_search`、`author_prefix`），驱动 `workUrls.ts`、详情作者标签前缀（如 `"UP主: "`）与右键菜单预判（注：`workUrls.ts` 对 `hunter` 多源聚合作品保留 `pixiv.net`/`danbooru.donmai.us` 外链兜底及兼容别名 `isDouyinFavorites*`） |
| `metrics_ui` | `object` | 否 | 前端声明式互动计数配置（`view_label`、`retweet_label`、`reply_label`、`bookmark_label`、`extra_metrics: Array<{key, label}>`），将核心指标文案本地化并从 `extra_metadata.stats_extra[key]` 渲染扩展计数（如 `danmaku_count`、`coin_count`） |
| `online_unfav_ui` | `object` | 否 | 前端在线取消收藏弹窗与提示配置（`title`、`button_tip`、`batch_item_label`、`queued_hint`、`default_actions`、`options: [{id, label, default_checked}]`），驱动 `OnlineUnfavModal.vue`、`AppModalsHost.vue` 与详情页入口 |
| `target_ui` | `object` | 否 | 前端目标画师列表展示配置（`id_prefix`、`case_insensitive`、`compact_long_id`、`preview_limit`、`thumb_height`），驱动 `TargetListsCard.vue` 与 `targetExtractor.ts` |
| `modes` | `Array<{id, title, description}>` | 是 | 可用运行模式列表（如 `update`、`traverse`），按数组顺序渲染按钮 |

---

## 三、`config_schema.json` 动态表单契约

前端 `CatsWorkspaceView.vue` + `CatsConfigPanel.vue` 采用双栏主从设置布局（左栏固定「日志」子页 + `pages[]` 子页面列表，右栏单列行式设置），完全依据 `pages[]` 动态渲染：

- **Page 结构**：`id`、`title`、`description`、`sections[]`。
- **Section 结构**：`id`、`type`（默认 `"fields"` | `"target_lists"` | `"favcat_selector"` | `"collects_selector"` | 兼容别名 `"douyin_collects"` | `"action_preview"`）、`title`、`description` / `description_template`（支持 `{dotted.key}` 与 `{dotted.key.length}` 插值）、可选 `env_widgets`（`["cookie_sync", "collects_sync", "browser_probe"]`，声明在该分区标题栏嵌入「更新 Cookies」、「获取收藏夹分组」或「Chrome 9222 就绪」控件）：
  1. `fields`（默认）：单列行式设置列表（一行一个配置项，左标题与副说明 + 右现代化控件）。
  2. `target_lists`：等高图库式目标列表，顶部输入框提交时统一调用 `POST /api/plugins/{id}/resolve-targets`（携带 `{text, list_key}`）由后端插件 `core_hooks.resolve_targets` 解析提取并即时去重落盘；`lists[0]` 支持可选字段 `id_prefix`、`case_insensitive`、`compact_long_id`、`item_label`、`empty_text`、`show_previews` 覆盖 `manifest.target_ui`（缺省回退至 `manifest.target_ui`），并支持可选 `item_filter`（`{key: str, default: str, options: Array<{label, value}>}`，按目标条目在独立字典键如 Twitter `targets.media_types` 存储每项筛选维度），按配置展示紧凑条目与等高缩略图预览条。
  3. `favcat_selector`：EHentai 专用 0–9 收藏夹等高图库式多选列表（与 `target_lists` 对齐视觉排布，无添加输入框），绑定 `key`（含全选/反选/清空与实时收藏夹封面预览）。
  4. `collects_selector`（兼容保留旧别名 `douyin_collects`）：通用动态多收藏夹分组选择器（渲染 `DouyinCollectsCard.vue`），默认绑定 `crawler.disabled_collects_ids`，支持手动点击「获取收藏夹分组」、单收藏夹勾选启停与实时收藏夹封面预览；支持可选配置项 `thumb_height`、`handle_prefix`、`show_uncategorized_toggle`、`uncategorized_handle`、`uncategorized_label`、`uncategorized_key`、`exclude_handles`、`master_switch_key`、`master_switch_label`、`sync_tip` 与 `empty_hint`（`douyin_collects` 缺省自动回退至历史抖音默认参数）。
  5. `action_preview`：通用 Schema 驱动的只读动作预演卡片（渲染 `PluginActionPreviewCard.vue` + 模块级内存持久化 `pluginPreviewStore.ts`，仅在下次预演或关闭程序时释放），支持输入框与从 `config[target_list_key]` 提取快选目标，点击执行时调用 `POST /api/plugins/{id}/actions/{action}` 并透传当前内存表单配置 `config_override`（不落盘、支持 `AbortController` 取消），展示统计摘要、错误横幅与分组结果（`llm_dropped` / `rule_dropped` / `kept`（树形挂载关联被丢弃项） / `local_references`）；声明式属性含 `action`、`save_action`（可选，存在且预演返回有效 `cache_payload` 时展示保存按钮）、`save_button_label`、`target_list_key`、`input_placeholder`、`run_button_label`。
- **支持的 `fields[].type`**（均可选 `hint` / `unit` / `control_style` / `global_key` / `hide_reset_global`；声明 `global_key` 的字段按方案 A 支持留空/`null` 继承 `data/app_settings.json` 中的 `plugins_global` 全局默认值，并展示「全局」标识；未设置 `hide_reset_global: true` 时在单插件覆盖态展示「恢复全局」按钮）：
  - `boolean`：现代化圆角胶囊开关（点击整行切换）
  - `segmented`：现代化胶囊分段选择器（含 `options: Array<{label, value}>`，适用于 2–3 项互斥选项如图片画质、动图格式）
  - `select`：Fluent 下拉选择（含 `options: Array<{label, value}>`）
  - `number`：数字输入（支持 `min` / `max` / `step`；`0~2` 小数区间或 `control_style: "slider"` 自动渲染 Fluent 滑块，其余渲染深色步进器并自动夹紧）
  - `folder_path`：本地文件夹路径（支持「选择目录」、资源管理器打开与清空）
  - `text`：单行文本
  - `textarea`：普通多行文本输入框（堆栈布局，支持可选 `rows` 与 `placeholder`）
  - `nullable_text`：可空文本（留空写为 `null`）
  - `secret_text`：单行脱敏文本（支持显示/隐藏与一键复制；后端 `serialize()` 返回占位符 `••••••••`，保存时若原样提交占位符自动保留磁盘原密钥）
  - `secret_textarea`：脱敏多行文本框（默认遮罩保护，展开后可查看/编辑/复制/清空；可选 `mask_in_response: true` 开启后端脱敏）
  - `tag_list`：Fluent 标签胶囊输入框（渲染 `TagChipInput`，支持回车/逗号/多行粘贴添加、自动去重与退格删除，显示实时条目数；可选 `tone: "default" | "negative"` 与 `placeholder`）
  - `string_list`：多行路径/标签列表（按换行符拆分为 `string[]`，显示实时条目数）
  - `action_job`：后台异步长任务控制行（渲染 `PluginActionJobRow.vue`；支持切页状态恢复、WS `phanes:plugin-job-update` 实时进度与轮询兜底、启动/取消按钮；声明字段含 `job_type`（如 `"translate_existing_titles"`）、`action_label`、可选 `action_params` 对象（如 `prefer_jp_content_text: boolean`、`jp_tag_namespace: string`），后端在启动请求未显式覆写时自动从 Schema 读取该 `action_params`）

---

## 四、子进程启动与生命周期契约

### 1. 启动命令、多槽位隔离与运行环境
由 `PluginManager.start_plugin(..., instance_id="default", extra_args=None, extra_env=None, entry_override=None)` 拉起：
```text
<sys.executable> -u <entry_path> --mode <effective_mode> [--single-creator <handle>] [--max-pages <n>] [<extra_args>...]
```
- **多子进程槽位**：`ManagedPlugin` 内部通过 `instances: dict[str, PluginInstance]` 管理多个隔离槽位；默认槽位为 `"default"`（向后兼容既有单实例插件），多会话插件可按 `session_id` 派生独立子进程，不设并发数量上限。
- `cwd`：固定为插件目录 `plugins/<plugin_id>/`
- 环境变量：强制注入 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`PHANES_PLUGIN_ID`、`PHANES_INSTANCE_ID`；父进程 `PhanesDBCoreServer` 启动后还会自动注入 `PHANES_RATELIMIT_URL` / `PHANES_RATELIMIT_TOKEN`（跨子进程域名限速与 429 冷却协调）以及 `PHANES_CDP_HUB_URL` / `PHANES_CDP_HUB_TOKEN`（供 `core.cdp_hub.open_cdp_connection` 通过主后端 `CDPHub` 复用唯一上游 Chrome 调试连接，首包以 `PhanesHub.connect` 声明目标地址与客户端标识，独立脚本无环境变量时平滑回退直连 Chrome）
- 进程标志：Windows 下设置 `CREATE_NO_WINDOW`（无黑框）
- `stdout` 管道行缓冲上限：`limit = 16 * 1024 * 1024`（16 MiB），避免大批量 `works_batch` 触发 `StreamReader` 64 KiB 限制
- **Cookies 与收藏夹同步策略**：`PluginManager.start_plugin()` 启动子进程前**不再**额外发起 Chrome 9222 Cookies 同步请求（Pixiv / EHentai / Hunter / Douyin / Bilibili 等保留配置页手动「更新 Cookies」入口）；Twitter 插件在浏览器模式爬取中复用已建立的爬虫 CDP 连接顺便通过 `Storage.getCookies`（降级 `Network.getAllCookies`）刷新本地 Cookies 并广播 `cookies_synced`，接口模式（`crawler.crawl_mode="api"`）基于 `plugins/twitter/twifork/` 协议包（参考 `PawiX25/twifork` v2.5.0）运行，优先复用已保存 Cookies（兼容 Cookie 头字符串、JSON 字典与 JSON 列表），缺失或过期且配置了 `auth_info_1` + `password` 时尝试一次 `LoginFlow` 自动登录并回写新 Cookies（遇 code 326 / `/account/access` / Cloudflare 403 暂停发 `verification_required` 等待人工验证后 `RESUME`）；Douyin 插件浏览器模式沿用调试 Chrome 登录态，接口模式（`crawler.crawl_mode="api"`）支持 `supports_cookie_sync=true` 同步/保存 `auth.cookies`（`mask_in_response: true` 脱敏），同时保留手动「获取收藏夹分组」（`POST /api/plugins/douyin/sync-collects`）及启动爬虫时自动同步收藏夹分组并广播 `collects_synced`；JMComic 插件完全不依赖 Chrome 9222，主推移动端 API 账号密码登录（脱敏 `secret_text` 存储，预留网页端 `AVS` Cookie 备用），同样支持手动「获取收藏夹分组」（`POST /api/plugins/jmcomic/sync-collects`）与爬取期自动同步收藏夹分组并广播 `collects_synced`；Bilibili 插件采用纯 Web API（`curl_cffi` TLS 指纹伪装 + WBI 签名 + 独立持久化 `web_device.json`），不依赖 Chrome 9222，支持配置页「更新 Cookies」与 `/x/web-interface/nav` 在线校验、仅通过配置页手动「获取收藏夹分组」（`POST /api/plugins/bilibili/sync-collects`）同步自定义收藏夹（Bilibili 爬虫子进程不广播 `collects_synced`），遇风控码（`-352`/`-412`/`v_voucher`）或 POST 写入风控时零重试触发主机端点冷却并暂停发出 `verification_required`。
- **每天第一次打开自动运行增量模式**：支持 `modes[].id == "update"` 的插件（当前为 `twitter` / `pixiv` / `ehentai` / `douyin` / `jmcomic` / `bilibili`）在 `default_config.json` 与 `config_schema.json` 中提供开关 `crawler.auto_run_update_on_startup`（默认 `false`，界面文案「每天第一次打开时运行增量模式」）。开启后，核心后端 `PhanesDBCoreServer._startup_maintenance_pipeline` 在完成冷启动 15 秒保护与本地目录对账后，调用 `PluginManager.start_startup_incremental_plugins()` 错峰以 `mode="update", persist_mode=False` 自动启动一次增量抓取（不覆盖用户已保存的 `run_mode`，跳过已运行槽位，副窗口接入不重复触发）；成功拉起后按插件维度将本地自然日（`YYYY-MM-DD`）原子落盘至 `plugins/<id>/data/startup_incremental_state.json`，同一自然日内再次启动自动跳过，启动失败时不落盘以便下次重试，跨日后自动恢复触发。
  - **依赖调试浏览器的无打扰等待**：`PluginManager` 通过 `manifest.supports_browser_probe` 与 `core_hooks.inspect_crawl_readiness(cfg, cdp_connected=False, chrome_probed=False/True)` 敏感度对比判定插件当前配置是否依赖调试浏览器（零站点硬编码；如 `crawl_mode="api"` 不依赖浏览器，不等待直接按原流程执行）。依赖调试浏览器且尚未连接/就绪时，仅执行零 WS 握手的被动端口探测（`probe_chrome_port_passive`），未就绪则按归一化 `(addr, user_data_dir)` 去重放入后台等待队列，期间不刷屏报错、**不提前写当日日期**；一旦检测到浏览器就绪或 `CDPHub` 建连唤醒 watcher，错峰调用 `start_plugin(mode="update", persist_mode=False)` 真正启动成功后才落盘当日日期。手动启停对应插件默认槽位会自动移除其等待项。
- **单目标串行去重队列与异常熔断（`core/plugin_manager/queue_ops.py`）**：每插件默认槽位维护 `active_task` 与 `task_queue`（按 `dedup_key` 幂等去重；排队中同目标从 `update` 收到 `traverse` 请求时原地升级）；空闲时直接以 `persist_mode=False` 拉起子进程（不修改 `config.json`），忙碌时入队等待前序进程退出后串行出队；不同插件仍并行执行。若子进程发出 `auth_error` 事件或在非零退出前输出认证失效 / CDP 断连信号，父进程自动熔断清空该插件剩余队列并广播 WS `plugin_queue_halted`（单目标 404/无权限等非认证错误继续出队下一项）。`ehentai` 的 `--single-creator` 同步兼容 `favcat_<0-9>`（临时限定单收藏夹增量/遍历扫描）与原单图集 URL/gid。

### 2. 父 → 子 `stdin` 控制指令（逐行 UTF-8）

| 指令 | 触发时机 | 子进程约定行为 |
| :--- | :--- | :--- |
| `STOP\n` | 用户点击停止、单画师替换或应用退出 | 取消当前异步任务、平滑释放浏览器标签/FFmpeg 子进程并退出；若 8 秒内未退出，Windows 下优先执行 `taskkill /F /T /PID` 清理整个子进程树，非 Windows 或兜底执行 `proc.kill()` |
| `RESUME\n` | 用户自行完成人机验证后前端调用 `POST /api/plugins/{id}/resume`（可选先 `sync_cookies=true` 重同步 Cookies） | 从 `verification_required` 挂起态恢复，重新读取磁盘最新配置与 Cookies 后重试当前请求（严禁在子进程内以任何方式自动绕过或求解验证码） |
| `UNFAVORITE {json}\n` | 抖音爬虫运行期间用户触发在线取消收藏（`douyin`） | 载荷 `{req_id, aweme_id, aweme_type, uid}`；爬虫运行中优先经此 RPC 执行（接口模式下非阻塞风控不抢占主抓取验证横幅）；爬虫未运行时按模式走接口直连（批量复用会话）或已连接 `CDPHub` 即时执行，失败/未就绪时静默入队待办 |
| `MOVE_FAVORITE {json}\n` | 抖音爬虫运行期间用户触发移动收藏夹（`douyin`） | 载荷 `{req_id, aweme_id, to_collects_id, to_collects_name, from_collects_id}`；爬虫运行中优先经此 RPC 执行；爬虫未运行时按模式走接口直连（批量复用会话）或已连接 `CDPHub` 即时执行，失败/未就绪时静默入队待办 |
| 自定义指令（经 `send_command`） | 如 `PAUSE` / `RESUME` / `UPDATE_POLICY {...}` | 按目标 `instance_id` 精准投递至对应子进程 `stdin` |

---

## 五、子 → 父 `stdout @@EVENT@@` 事件协议

插件通过 `core.plugin_sdk.emit_event(type, data)` 向 `stdout` 输出单行 JSON：
```text
@@EVENT@@{"type": "<event_type>", "data": { ... }}\n
```
`stderr` 所有非空行均被核心直接捕获为 `ERROR` 级别插件日志。

### 支持的事件类型

| `type` | 核心载荷 `data` | `PluginManager` 副作用 |
| :--- | :--- | :--- |
| `log` | `{"time": "HH:MM:SS", "level": "INFO\|SAVE\|MOVE\|PACE\|WARN\|ERROR", "component": str, "timing": str, "message": str}` | 写入内存日志队列并经 WS `plugin_log` 推送前端 |
| `status` | `{"state": "running\|paused\|stopped", "mode", "round", "users", "completed_users", "active_target", "active_page", "tweets", "tags", "downloaded", "copied", "skipped", "failed", "bytes", "speed_mb_s", "stubbed_images", "elapsed"}`（`speed_mb_s` 为最近 15 秒滑动窗口下载吞吐量，单位 MB/s） | 合并保留核心维护的 `db_works_saved` / `db_tags_saved` / `single_creator` / `active_task` / `queue` / `queue_size` / `readiness` / `verification`（若事件未显式覆盖）后广播 WS `plugin_status` |
| `auth_error` | `{"message"?: str, "reason"?: str}`（严禁含明文 Cookie/凭据） | 在当前槽位标记致命认证异常并记录 `ERROR` 日志；子进程退出后触发单目标队列自动熔断（清空剩余待跑任务并广播 WS `plugin_queue_halted`） |
| `verification_required` | `{"url"?: str, "reason"?: str, "message"?: str, "supports_cookie_sync"?: bool}`（仅校验放行 `http://`/`https://` URL，严禁含明文 Cookie） | 在当前槽位写入 `status.verification = {required: true, url, message, reason, supports_cookie_sync}`（保持 `state="running"`）、记 `WARN` 日志并广播 WS `plugin_status`；子进程暂停挂起，等待用户在真实浏览器人工完成验证后由父进程发 `RESUME\n`（或 `STOP\n`） |
| `creator_profile` | `{"source", "handle", "display_name", "external_id"?, "bio"?, "avatar_url"?, "banner_url"?, "followers_count"?, "following_count"?, "external_urls"?, "library_root", "folder_rel_path", "group_name"?, "group_type"?, "favcat"?, "favcat_name"?, ...}` | 写入对应插件 DB `creators` 表，异步缓存头像，广播 WS `creator_updated` |
| `works_batch` | `{"items": WorkPayload[]}` | 调用 `upsert_crawled_works_batch` 增量合并入库并更新 FTS5，记录 `[DB]` 耗时日志并广播 `plugin_status` |
| `tag_translations` | `{"entries": Record<string, {zh?, zh_tw?, en?, ko?, romaji?}>}` | 合并写入持久化词典 `data/tag_translations.json` |
| `file_saved` | `{"source", "creator_handle", "work_id", "media_index", "rel_path", "library_root", "file_size"}` | 调用 `probe_media_file` 补全精确像素宽高/视频时长/字节数并刷新作品与画师统计 |
| `cookies_synced` | `{"status_text", "cookie_count", "uid"?, "account_name"?}`（不含明文 Cookie） | 记录脱敏 `SAVE` 日志，重新序列化插件配置并广播 WS `plugin_updated` 刷新前端账号状态 |
| `collects_synced` | `{"count", "status_text"?}` | 记录 `SAVE` 日志，重新序列化插件配置并广播 WS `plugin_updated` 刷新前端「收藏夹」子页面分组列表 |
| `config_updated` | `{"message"?, "status_text"?, ...}` | 可选记录 `SAVE` 日志，重新序列化插件配置（`probe_env=False`）并广播 WS `plugin_updated` 同步子进程落盘后的最新配置（如自动消费待爬取项） |
| `works_relocated` | `{"source", "work_ids": int[], "from_creator_ids": int[], "to_creator_ids": int[], "to_creator_id"?, "invalidate_all"?: bool, "moved_count": int}` | 精准失效对应分库 `_media_path_cache`（`invalidate_all=true` 时清空整库缓存）、标记首屏快照待刷新并广播 WS `work_moved` 同步全部前端窗口 |
| `douyin_unfavorite_result` | `{"req_id", "aweme_id", "ok", "status_code", "message"}` | 经通用子进程 RPC（`PluginManager.request_plugin_rpc`）按 `(plugin_id, result_event, req_id)` 唤醒等待中的 Future（子进程退出/崩溃时自动结算为 `crawler_exited`） |
| `douyin_move_favorite_result` | `{"req_id", "aweme_id", "ok", "status_code", "message"}` | 同上，用于唤醒抖音实时移动收藏夹 RPC Future |
| `hunt_mascot_state` | `{"session_id", "mascot_state", "cooldown_sec"?}` | 捕猎会话同步 Rive 8 态（含 429 冷却触发 `chewing_gum`）至 `hunter_sessions.db` 并广播 WS |
| `hunt_candidate_added` | `{"session_id", "candidate": HuntCandidateItem}` | 捕猎候选落盘暂存区后实时广播至前端候选网格 |
| 自定义扩展事件 | 任意 JSON `data` | 透传至通过 `PluginManager.register_event_handler(event_type, fn)` 注册的业务处理器；非 `"default"` 槽位广播的 WS 事件附带 `instance_id` 字段 |

### `works_batch.items[]` 标准字段
- **必填/核心字段**：`source`、`work_id`、`creator_handle`、`library_root`、`folder_rel_path`
- **元数据字段**：`source_url`、`creator_display_name`、`creator_group_name`、`creator_group_type`、`creator_favcat`、`creator_favcat_name`、`author_external_id`、`author_handle`、`author_name`、`author_avatar_url`、`title`、`content_text`、`expanded_urls`（兼容 `expanded_urls_json`）、`tags` (`[{name, translated_name?, namespace?}]`)、`lang`、`reply_count`、`retweet_count`、`like_count`、`bookmark_count`、`view_count`、`is_retweet`、`quoted_work_id`、`is_sensitive`、`published_at`、`extra_metadata`（兼容 `extra_metadata_json`）
- **媒体列表 `media_files[]`**：`[{"media_index", "rel_path", "original_url", "media_type", "width", "height", "duration_ms", "bitrate", "file_size"?, "alt_text"}]`

---

## 六、父进程可选协议 Hook 契约（`core_hooks.py`）

为避免在 `core/` 中硬编码第三方站点协议，毫秒级轻量动作由 `core/plugin_manager/hook_loader.py` 以 PEP 420 命名空间包 `plugins.<plugin_id>.core_hooks` 惰性加载并缓存（严禁向 `sys.path` 注入插件目录；单插件导入异常自动降级并记 `ERROR` 日志）。插件仅按需实现以下标准可选函数：

| Hook 函数签名 | 调用方 | 职责与返回值 |
| :--- | :--- | :--- |
| `normalize_config(merged: dict, default_cfg: dict) -> dict` | `ManagedPlugin.save_config` | 站点私有字段清洗、目标列表去重、历史键裁剪与静态 Cookie 状态回填 |
| `async resolve_targets(raw_text: str, config: dict, list_key: str = "") -> dict` | `POST /api/plugins/{id}/resolve-targets` | 返回 `{"targets": list[str], "resolved": list[dict], "failed": list[dict]}`；可选接收 `list_key` 区分同一插件下多套 `target_lists` |
| `inspect_cookies(cookie_str)` / `async verify_cookies_online(cookie_str, proxy=None, meta=None, *, use_system_proxy=True)` / `format_cookie_status(meta) -> str` / `apply_synced_cookies(cfg, cookie_str, meta)` | `core/cookie_sync` & `PluginManager.sync_plugin_cookies` | 站点 Cookie 静态解析、在线登录态校验、账号状态文案格式化（供 `twitter`/`pixiv`/`ehentai`/`hunter`）与配置补丁回写（`use_system_proxy` 按签名兼容透传） |
| `async sync_collects(config, plugin_dir, *, timeout=35.0, chrome_profile="") -> dict` | `POST /api/plugins/{id}/sync-collects` | 返回 `{"collects": list[dict], "status_text": str, "config_patch": dict}` |
| `resolve_folder_role(creator_detail: dict, config: dict) -> dict` | `core/routes/work_actions.py` | 返回 `{"is_likes_folder": bool, "can_move_favorite"?: bool}`（`can_move_favorite` 缺省回退为 `is_likes_folder`，允许如本地收藏等非在线收藏夹目录声明支持移入收藏夹） |
| `async unfavorite_work(work_detail: dict, config: dict, ctx: UnfavoriteContext) -> dict` | 单条与批量在线取消收藏路由 | 执行站点在线取消收藏，可抛出 `OnlineActionError` 或通过 `ctx.request_rpc(...)` 复用运行中子进程 |
| `list_favorite_folders(config: dict, db_creators: list[dict]) -> list[dict]` | `GET /api/plugins/{id}/favorite-folders` 与移动收藏夹路由 | 零网络阻塞合并配置与本地分库创作者记录，返回可选目标收藏夹列表（含 `folder_id`、`name`、`handle`、`folder_rel_path`、`can_be_target` 等） |
| `async move_favorite_work(work_detail: dict, target_folder: dict, config: dict, ctx: MoveFavoriteContext) -> dict` | `POST /api/works/move-favorite` | 执行远端移动收藏夹（或原子入队待办），返回 `mode`/`queued`/`extra_metadata_patch`，失败抛出脱敏 `OnlineActionError`；可选通过 `ctx.batch_stack` / `ctx.batch_state` 在单次批量请求作用域内复用会话并在批次结束时自动释放 |
| `async fetch_work_metrics(work_detail: dict, config: dict) -> dict` | `POST /api/works/{id}/refresh-metrics` | 仅对 `supports_work_metrics_refresh=true` 插件调用；返回 `{"ok": bool, "metrics"?: dict[str, int], "stats_extra"?: dict[str, int], "error"?: str}`（`stats_extra` 由路由层清洗并写回 `extra_metadata.stats_extra`） |
| `async run_action(action: str, payload: dict, config: dict, ctx: dict) -> Any` | `POST /api/plugins/{id}/actions/{action}` | 通用动作分发入口（兼容同步与 `async` 函数）；`ctx` 含 `plugin_id`、`source`、`plugin_dir`、`db_path`、`library_path`、`project_root`；参数校验失败抛 `ValueError`（映射 `400`），不支持的动作抛 `KeyError`（映射 `404`）；返回值挂载于响应 `data` 字段（如 JMComic `preview_author_dedup` 返回 `target`、`llm_error`、`summary`、`items`） |
| `inspect_crawl_readiness(cfg: dict, *, cdp_connected: bool = False, chrome_probed: bool = False, target_kind: str = "") -> dict` | `PluginManager.evaluate_plugin_readiness`（`/api/plugins`、`crawl-target`、CDP 状态变更） | 纯本地/内存零网络延迟返回 `{"ready": bool, "auth_kind": "cookies"\|"browser"\|"credentials"\|"public"\|"none", "reason": str}`；按插件认证方式判定是否可直接触发单目标爬取（如 Cookie/凭据存在、CDP 已连接或被动探测就绪、公开目标免登录等），绝不输出敏感明文 |
| `resolve_single_crawl_target(cfg: dict, target_ref: dict, *, creator_row: dict \| None = None) -> dict \| None` | `POST /api/plugins/{id}/crawl-target`（经 `PluginManager.resolve_single_crawl_target`） | 将前端结构化目标引用（`kind="creator"\|"config_target"\|"collection"`；`creator` 已按 `(source, creator_id)` 查库传入 `creator_row`）翻译为 `{"cli_token": str, "dedup_key": str, "display_label": str, "target_kind": str}`；无效目标返回 `None` 或抛 `ValueError` |

---

## 七、公共 SDK 与安全红线

1. **Chrome 158 零打扰红线与 CDP 复用保活**：插件与 `CDPHub` 均不得在空闲、启动初始化或查询 `GET /api/plugins/cdp-status` 时主动探测连接 `127.0.0.1:9222` WebSocket；`core/cookie_sync/`、`plugins/douyin/collects_sync.py` 与各 CDP 爬虫子进程统一经 `core/cdp_hub/` 按需懒建连并按 `(addr, user_data_dir)` 分桶保活复用（单飞锁防并发重复弹窗、租约退出或崩溃自动回收本租约新建临时页签），用户可在 CATS 全局配置「插件管理」页查看连接状态或手动断开；`crawler.auto_run_update_on_startup` 默认 `false`，仅在用户显式开启时才允许启动自动抓取。
2. **Cookie 脱敏**：插件日志与异常消息严禁输出 Cookie 原始字符串。
3. **公共工具复用与防裸拷贝红线**：新插件优先复用 `core.creeper`（含内置 Chrome UA、异步限速 `Downloader`、并发 `Engine`）与 `core.plugin_sdk`（`configure_utf8_stdio`、`emit_event`、`install_structured_logger`、`sanitize_filename`、`start_stdin_control_loop`、`atomic_link_or_copy`、`atomic_link_or_copy_tree`、`atomic_promote_file`、`normalize_optional_bool`、`normalize_bool`、`load_plugins_global_config`、`apply_global_plugin_fallback`、`load_plugin_config`、`resolve_plugin_proxy_settings`、`resolve_llm_proxy_settings`、`build_httpx_proxy_kwargs`、`resolve_plugin_library_path`、`load_trashed_work_ids`、`load_blacklisted_work_ids`、`get_spider_blacklisted_ids`（按 `include_trashed` 分键缓存并兼容预置 `blacklisted_ids`）、`SlidingThroughputMeter`）。`core/` 与 `plugins/` 严禁裸调 `shutil.copy`/`copy2`/`copyfile`/`copytree`（由 `tools/lint_arch.py` 的 `no-raw-file-copy` AST 门禁阻断，排除 `core/plugin_sdk.py`，特殊场景须单行 `# noqa: raw-copy` 豁免）。
4. **人机验证人工交接红线**：任何插件与核心严禁自动求解、点击通过、等待绕过或计算 Proof-of-Work 绕过 CAPTCHA / 反爬人机挑战；遇到验证门禁时必须严格遵循 `检测 → 暂停 → 发出 verification_required → 等待 stdin RESUME → 重载 Cookies 并重试` 的人工交接契约。

---

## 八、插件 UI 主题注入与零字面量色契约

1. **宿主全量 Token 注入**：插件配置面板由宿主 Schema 渲染，若未来插件扩展独立/自绘前端界面（`.vue` / `.css` / `.ts` / `.html`），统一运行在宿主同源上下文下，直接继承宿主注入到 `:root` 的全部主题 CSS 变量（单一真相源见 `ui/src/theme/tokenRegistry.ts` 与 `ui/src/styles/tokens.css`），无需也禁止各自加载独立配色表。
2. **零字面量色与引用存在性门禁**：`plugins/*` 下 `manifest.json`、`config_schema.json`、`default_config.json`（及 manifest 声明的自定义静态 `schema_file`/`default_config_file`，排除运行态 `config.json`）与全部前端源码文件（`.vue`/`.css`/`.ts`/`.tsx`/`.js`/`.jsx`/`.html`）一律纳入 `tools/lint_arch.py`（`tools/lint_colors.py`）零基线静态门禁：
   - 严禁出现任何 `#hex`、`rgb[a]()`、`hsl[a]()`、`oklch()`、`oklab()` 或具名色（仅放行 `transparent` / `currentColor` / `inherit`）；
   - 所有 `var(--x)` 引用必须存在于 `ui/src/theme/tokenRegistry.ts`、系统变量或同文件局部布局变量中，严禁插件私自定义私有色值变量；
   - `manifest.json` 的站点配色仅允许通过语义角色枚举 `badge_tone`（`accent` | `info` | `warning` | `danger` | `purple`）声明，由通用 UI 组件按语义 Token 渲染，不向 `core/` 或 `ui/src/` 新增任何站点硬编码分支（架构红线 3）。
3. **新增语义色评审流程**：若某插件确需现有 L2 语义 Token 无法覆盖的新配色角色，必须先在 `ui/src/theme/tokenRegistry.ts` 与 `ui/src/styles/tokens.css` 统一评审登记并补充明/暗预设派生规则，再在插件中通过 `var(--<registered-token>)` 引用。
