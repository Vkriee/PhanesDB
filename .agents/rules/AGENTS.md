# PhanesDB Agent 工作准则（常驻核）

> **定位**：`PhanesDB` — 去容器化深色无边界沉浸式画廊（Spatial 主线）与多站点媒体库工作台（Windows 10；Python 3.14 Async + SQLite WAL/FTS5 + Vue 3/TS + C# WebView2；Classic Fluent 为兼容分支）。
> **总则**：严控上下文、先审方案再改代码、改完跑通验证。

## 一、任务分级与门禁

- **L0**：明确文案/typo，或执行 `docs/plans/README.md` 标为现行的无歧义步骤。
- **L1**：单点改动（≤3 文件），先给 3~5 行最小改动点，获准后改。
- **L2**：跨端/协议/DB/并发/新子系统，先输出改动清单、跨端联动与清理、关键假设与边界、故障预演（对照 `docs/guides/backend-pitfalls.md`），获准后改。
- **禁读**：`data/`、`ui/dist/`、`plugins/*/data/`、`*.db`、`*.sqlite`、`*.exe`、`*.ico`、`*.riv`。
- **检索与 Repro-First**：先用 `tools/ctx.py` 或离线单测复现，禁全仓遍历；源码 >150 行须局部读。常规单点 Bug 诊断 ≤3 轮只读 / ≤5 片段（全仓审计与 L2 评审不受此限，仍须先查索引）；预计读 ≥4 源码文件或查影响面时，委派只读 `research` 子代理（默认轻量高性价比模型，禁贴源码，≤25 行简报）。上下文重时建议 `/compact`。
- **防打补丁**：同 Bug 连修 2 次未解立即停手重做根因分析，禁堆特判或注释测试。
- **禁省事降标**：严禁为了省事跳过必做的优化项（如批量化/消 N+1、索引与缓存、非阻塞及真实大库规模考量）。
- **耗时操作前置策略**：凡涉及前端 UI 强相关的可预计耗时操作（冷启首交互、全库聚合/检索、切页、批操作、外部 API/模型、重解码等），**须在方案阶段量化评估并前置应对策略**（见 `docs/guides/ui-design.md` 与 `docs/guides/backend-pitfalls.md`），禁假设小库秒返或事后打补丁。

## 二、执行指纹（PowerShell 5.1，`;` 分隔查 `$LASTEXITCODE`）

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
Push-Location ui; npm.cmd run typecheck; npm.cmd run test:theme; npm.cmd run test:strip; npm.cmd run build; Pop-Location
.\.venv\Scripts\python.exe tools\gen_code_map.py; .\.venv\Scripts\python.exe tools\lint_arch.py  # 索引+9项门禁(漂移/站点/规则体积/@role/裸拷贝/零硬编码色与Token一致/依赖环与分层/路由私有直访/红灯巨石棘轮)
.\.venv\Scripts\python.exe tools\gen_host_theme_defaults.py; .\.venv\Scripts\python.exe tools\host_compiler.py  # host/*.cs(C#5/csc.exe)
.\.venv\Scripts\python.exe tools\ctx.py {ui-text|symbol|component|probe-role}
```

## 三、按需文档路由表

> `docs/contracts/*.md` 与 `docs/architecture.md` 为现行真相源；`docs/plans/`（状态见 `docs/plans/README.md`）仅作草案/历史档案，严禁替代契约。

| 场景 | 文档（按行号局部加载） |
| :--- | :--- |
| 文件 / 接线 / 路由 / 插件能力 | `docs/generated/{file_index,ui_wiring,plugin_matrix,routes_index}.md`（只读） |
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

## 四、7 条架构与模块化硬红线

1. **多库 `(source, id)` 寻址**：跨模块传 `creator_id`/`work_id` 必带 `source`。*违例*：缺 `source`、跨库混查、`source or "twitter"` 等回退。
2. **分层与单向依赖**：后端 `server→routes→domain/services→db/infra` 且 `plugins→core`；前端 `components→composables→api→utils/theme→types`（见 `docs/architecture.md`）。*违例*：新增循环导入、`core/` 绕过 `hook_loader` 导 `plugins/`、业务改 `sys.path`、路由写裸 SQL 或新增 `db._*`/`srv._*` 直访、`types/`/`utils/` 反向导入。
3. **零站点硬编码、零字面量色与零裸拷贝**：站点差异走 `manifest.json`+`core_hooks.py`（`hunter` 除外）；色值走 `tokenRegistry.ts`/`tokens.css`；文件复用走 `core/plugin_sdk.py`。*违例*：`lint_arch.py` 报错，或新增站点特判 UI 组件/核心扫描器。
4. **回环直连与敏感零泄露**：访问 `127.0.0.1` 显式绕过代理（`ProxyHandler({})`/`Proxy=null`/`--no-proxy-server`/`proxy=None`）。*违例*：回环走代理；文件/日志/WS/报错含 Cookie/API Key 明文。
5. **原子落盘与迁移安全**：媒体/缩略图/配置/快照先 `.tmp`/`.part` 再 `os.replace`；Schema/配置变更走 `tools/migrations/` 幂等脚本+`tools/migrations/runner.py:create_migration_backup()`。*违例*：直覆目标、热路径加搬运逻辑、迁移前未备份。
6. **热路径与 UI 非阻塞**：冷启动 15s、分页、缩略图与切页禁阻塞。*违例*：后端热路径全表扫描/同步 `stat`/阻塞 I/O/主进程批推理；前端缺 `AbortController`/代际校验、滚动重算或串行 `await` 非首屏请求。
7. **增量模块化与存量隔离（禁顺手重构）**：新增文件/接口严守分层与阈值；存量巨石/基线冻结不扩增，非专题禁改无关存量；改既有🔴巨石须「外挂式增量」（新职责抽独立模块/Composable，巨石内仅薄接入，禁净增 >50 行或叠 Mixin；详见 `docs/guides/modularization.md`）。

## 五、收尾闭环

1. 按范围验证：后端/插件跑 `unittest`（核心逻辑含 2~3 故障注入用例）；前端跑 `typecheck`+`test:theme`+`test:strip`+`build`；`host/*.cs` 保 C#5/csc.exe 编译。
2. 禁越界重构与新旧并存；必跑 `tools\lint_arch.py`（9 项门禁）；变更同步契约与 `docs/architecture.md`（迁移走 `tools/migrations/`+`runner.py:create_migration_backup()`）；深坑入 `backend-pitfalls.md`。
3. 末尾给精确 `git add <文件>`、`git commit -m "<type>: <中文说明>"`、`git push`（禁 `git add .`）。
