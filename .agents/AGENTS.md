---
trigger: always_on
description: 项目核心开发与协作约束
---

# PhanesDB Agent 工作准则（常驻核）

> **定位**：`PhanesDB` — 去容器化深色无边界沉浸式画廊（Spatial 主线）与多站点媒体库工作台（Windows 10；Python 3.14 Async + SQLite WAL/FTS5 + Vue 3/TS + C# WebView2；Classic Fluent 为兼容分支）。
> **总则**：严控上下文、先审方案再改代码、改完跑通验证。
> **面向用户严禁堆砌术语**：所有向用户输出的内容，除非用户明确要求否则一律使用通俗语言，禁止输出大量文件名、变量名。
> **隐私安全**：绝对禁止将任何有关用户的个人、设备或业务敏感信息写进项目文件（含注释、日志、测试数据、样例配置与文档），包括但不限于本机路径、用户名、邮箱、账号/组织名、内网 IP/主机名、密钥/令牌/连接串及真实业务数据；
## 一、上下文控制
- **禁读**：`data/`、`ui/dist/`、`plugins/*/data/`、`*.db`、`*.sqlite`、`*.exe`、`*.ico`、`*.riv`、`docs/generated/file_index.md`（查文件归属/行数/巨石一律用 `tools/ctx.py file`，禁 `read_file` 直读）。
- **检索分流与委派**：
  - 有具体线索（界面文案/**样式**/报错/符号/组件名）→ 直接用 `tools/ctx.py`（`ui-text`/`symbol`/`component`/`grep`，多词 `--regex` 合并，**多文件用 `--file "A,B"` 或 `"A|B"`**，严禁全仓遍历及 `Select-String` 复扫）一步拿精确行号。
  - 只有模糊功能/业务模块 → 先用 `tools/ctx.py file` 查文件归属与巨石状态（查路由/插件能力/组件接线/契约行号按需看 `docs/generated/` 对应小索引）。
  - 预计读 ≥6 个源码文件或查跨模块影响面时，委派只读 `research` 子代理（轻量模型，同走 `ctx.py`，禁贴源码，≤25 行简报）。
- **精确与局部读取**：
  - 拿到检索结果后，只看路径和单行简介并排除明显无关的文件（例如测试文件、历史迁移脚本、旧版兼容界面、无关站点）；重复此操作：**先同轮并行打开最核心的 1~4 个文件，不缺上下文就停止重复，确实缺上下文再按需补读 1~4 个文件**，严禁把命中列表里的文件一次性全读完。
  - 代码文件超过 **150 行**时，不知目标行号先用 `tools/ctx.py outline <文件>` **或 `grep <文件> "<词>"`** 拿起止行号，读取必须显式指定 `StartLine` / `EndLine` 只读目标区块或命中行前后 **0~50 行**！严禁从头分段通读整个文件，仅在确需整体重构该文件时才允许全文读取。
  - 若需继续追踪已读取函数内部的关键字或下游调用：属于**当前文件内部**的，直接在本文件内定位行号（函数优先看大纲，**非函数关键字用 `tools/ctx.py grep <文件> "<词>"`，横向盘点 2~5 个已知文件可逗号传多文件加 `-C 2` 直接预览**）后局部读取，文件内部追踪关键字时禁止全仓检索；发现属于**跨文件下游调用**的，能从导入路径确定文件的直接定位该文件按大纲/行号局部读，否则再回到「检索分流 → 筛最核心 1~4 个文件 → 拿大纲/行号局部读取」流程循环推进，严禁在追踪下游时退回全文件读取。

### ctx.py 精准检索（优先单条覆盖，禁止使用 Select-String 复扫已查词或通配 **\* 目录）
- .\.venv\Scripts\python.exe tools\ctx.py file "trash|回收站" --regex --scope ui,core            # 查文件归属/行数/巨石（--red 仅🔴，--warn 🟡+🔴）
- .\.venv\Scripts\python.exe tools\ctx.py ui-text "最近更新|回收站|作品数" --regex --template-only  # 搜文案/模板/样式（默认 ui；--scope all 全仓；--file 支持逗号/正则）
- .\.venv\Scripts\python.exe tools\ctx.py symbol "localStorage" --scope ui --substring            # 查符号定义与引用（含 CSS；--file 支持逗号/正则）
- .\.venv\Scripts\python.exe tools\ctx.py component "GalleryView" --file "spatial|App.vue"        # 查 Vue 组件挂载 props/events/slots
- .\.venv\Scripts\python.exe tools\ctx.py grep "ui/src/components/artist/ArtistFolderHeader.vue" "transition|@keyframes" -r --section style -C 2  # 单/多文件查行号与预览
- .\.venv\Scripts\python.exe tools\ctx.py outline "ui/src/styles/motion.css"                      # 拉大文件函数/区块起止行号与地标（py/vue/ts/js/cs/css/md）
- .\.venv\Scripts\python.exe tools\ctx.py probe-role twitter -f handle=likes --work               # 探针验证站点角色/能力（-f 免 PS 引号转义，--json 输出结构化）

## 二、执行指纹（PowerShell 5.1，`;` 分隔查 `$LASTEXITCODE`）

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
Push-Location ui; npm.cmd run typecheck; npm.cmd run test:theme; npm.cmd run test:strip; npm.cmd run build; Pop-Location
.\.venv\Scripts\python.exe tools\gen_code_map.py; .\.venv\Scripts\python.exe tools\lint_arch.py  # 索引+8项门禁(漂移/站点/@role/裸拷贝/零硬编码色与Token一致/依赖环与分层/路由私有直访/红灯巨石棘轮)
.\.venv\Scripts\python.exe tools\gen_host_theme_defaults.py; .\.venv\Scripts\python.exe tools\host_compiler.py  # host/*.cs(C#5/csc.exe)
.\.venv\Scripts\python.exe tools\ctx.py {file|ui-text|symbol|component|probe-role}
```

## 三、按需文档路由表

> `docs/contracts/*.md` 与 `docs/architecture.md` 为现行真相源；`docs/plans/`（状态见 `docs/plans/README.md`）仅作草案/历史档案，严禁替代契约。

| 场景 | 文档（按行号局部加载） |
| :--- | :--- |
| 接线 / 路由 / 插件能力 | `docs/generated/{ui_wiring,plugin_matrix,routes_index}.md`（只读；文件归属/行数/巨石走 `tools/ctx.py file`，禁直读 `file_index.md`） |
| 契约章节速查 | `docs/generated/contracts_toc.md` |
| 契约索引与模块归属 | `docs/contracts/README.md` |
| 拓扑 / 依赖 DAG / 状态真相源 / 性能 | `docs/architecture.md` |
| REST / WS / 搜索语法 | `docs/contracts/frontend-backend-api.md` |
| 插件 Schema / 子进程 / `@@EVENT@@` | `docs/contracts/plugin-protocol.md` |
| C# 宿主 / 启动参数 / 多窗 / IPC | `docs/contracts/host-multiwindow-ipc.md` |
| DB Schema / 配置 / 缓存 / 命名 | `docs/contracts/storage-config-media.md` |
| UI 视觉 / 材质 / 动效 / 文案 | `docs/guides/ui-design.md` |
| 下载器 / CDN / 队列 / 解耦 / 故障注入 | `docs/guides/backend-pitfalls.md` |
| 新增模块 / 触碰🔴巨石 / 跨层 / 迁移 / `@role` | `docs/guides/modularization.md` |

## 四、架构与模块化硬红线

1. **多库 `(source, id)` 寻址**：跨模块传 `creator_id`/`work_id` 必带 `source`。*违例*：缺 `source`、跨库混查、`source or "twitter"` 等回退。
2. **分层与单向依赖**：后端 `server→routes→domain/services→db/infra` 且 `plugins→core`；前端 `components→composables→api→utils/theme→types`（见 `docs/architecture.md`）。*违例*：新增循环导入、`core/` 绕过 `hook_loader` 导 `plugins/`、业务改 `sys.path`、路由写裸 SQL 或新增 `db._*`/`srv._*` 直访、`types/`/`utils/` 反向导入。
3. **零站点硬编码、零字面量色与零裸拷贝**：站点差异走 `manifest.json`+`core_hooks.py`（`hunter` 除外）；色值走 `tokenRegistry.ts`/`tokens.css`；文件复用走 `core/plugin_sdk.py`。*违例*：`lint_arch.py` 报错，或新增站点特判 UI 组件/核心扫描器。
4. **回环直连与敏感零泄露**：访问 `127.0.0.1` 显式绕过代理（`ProxyHandler({})`/`Proxy=null`/`--no-proxy-server`/`proxy=None`）。*违例*：回环走代理；文件/日志/WS/报错含 Cookie/API Key 明文。
5. **原子落盘与迁移安全**：媒体/缩略图/配置/快照先 `.tmp`/`.part` 再 `os.replace`；Schema/配置变更走 `tools/migrations/` 幂等脚本+`tools/migrations/runner.py:create_migration_backup()`。*违例*：直覆目标、热路径加搬运逻辑、迁移前未备份。
6. **热路径与 UI 非阻塞**：冷启动 15s、分页、缩略图与切页禁阻塞，前端UI绝对禁止阻塞用户继续进行操作。*反面案例*：后端热路径全表扫描/同步 `stat`/阻塞 I/O/主进程批推理；前端缺 `AbortController`/代际校验、滚动重算或串行 `await` 非首屏请求；前端用户操作等待后端是否成功消息期间不能进行其它操作。
7. **增量模块化与存量隔离（禁顺手重构）**：新增文件/接口严守分层与阈值；存量巨石/基线冻结不扩增，非专题禁改无关存量；改既有🔴巨石须「外挂式增量」（新职责抽独立模块/Composable，巨石内仅薄接入，禁净增 >50 行或叠 Mixin；详见 `docs/guides/modularization.md`）。
8. **禁省事降标**：严禁为了省事跳过必做的优化项（如批量化/消 N+1、索引与缓存、非阻塞及真实大库规模考量）。
9. **耗时操作前置策略**：凡涉及前端 UI 强相关的可预计耗时操作（冷启首交互、全库聚合/检索、切页、批操作、外部 API/模型、重解码等），**须在方案阶段量化评估并前置应对策略**（见 `docs/guides/ui-design.md` 与 `docs/guides/backend-pitfalls.md`），禁假设小库秒返或事后打补

## 五、收尾闭环

1. 按范围验证：后端/插件跑 `unittest`（核心逻辑含 2~3 故障注入用例）；前端跑 `typecheck`+`test:theme`+`test:strip`+`build`；`host/*.cs` 保 C#5/csc.exe 编译。
2. 禁越界重构与新旧并存；必跑 `tools\lint_arch.py`（8 项门禁）；变更同步契约与 `docs/architecture.md`（迁移走 `tools/migrations/`+`runner.py:create_migration_backup()`）；深坑入 `backend-pitfalls.md`。
