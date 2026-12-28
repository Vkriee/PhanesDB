# PhanesDB 模块化拆分、数据迁移与文件标注规范

> **触发时机**：新增源码文件/模块、触碰 🔴 巨石文件、涉及跨层接口/拆分重构、或变更数据库 Schema / 本地存储 / 配置结构时加载本规范。

---

## 一、最小范围实施与模块化拆分原则

1. **严禁越界重构**：只改方案内列出的文件，禁止顺手“优化”无关模块。
2. **职责优先、弹性阈值（不唯行数硬拆）**：仅针对本次改动涉及的文件评估拆分，以**职责边界清晰、降低耦合**为第一准绳，行数为辅助预警信号：
   - **Python / TS 逻辑文件**：**500 行**作为职责审视预警线；超过 **700~800 行**或明显出现多职责混杂时必须拆分。
   - **Vue 单文件（`.vue`）**：总行数放宽至 **600~700 行**；更关注 `<script>` 逻辑是否超过 **300 行**，超限时优先将纯状态/算法抽离至 `composables/` 或 `utils/`，避免仅为压总行数将紧耦合模板拆成多层 props/emits 透传碎片。
   - **豁免范围**：单文件 C# 宿主（`host/*.cs`，保持零 VS 单文件 `csc.exe` 编译）、离线测试（`tests/`）、一次性迁移脚本（`tools/migrations/`）以及纯声明/常量/Schema/图标映射文件（如 `ui/src/icons.ts`、`core/db/schema_sql.py`）不套用行数拆分限制。
3. **反碎片化与拆分方式约束**：
   - **禁止伪拆分**：拆出的模块必须能一句话说清独立职责且输入输出明确；若拆完反而需要跨 4~5 个文件反复跳转才能读懂一条主流程，宁可保留高内聚单文件。
   - **克制 Mixin 横切，优先组合对象**：Python 模块优先拆为子包或独立协作对象（组合），**严禁为压行数继续向已有 Mixin 链叠加新 Mixin 共享 `self` 私有状态**；Vue 优先 `composables/` 与可复用子组件（`composables/` 增长至 30+ 文件时再按业务域建子目录）；插件保持 `plugin_runner` / `spider` / `parser` 职责分离。
4. **无用代码必须清理**：重构或路线变更后，必须同步删除被替代的旧文件、旧配置项、旧监控指标与旧文档描述，**严禁新旧两套逻辑并存**。
5. **禁止无限旧版兼容**：不要在业务代码里堆砌历史版本兼容判断；结构变更统一通过 `tools/migrations/` 一次性迁移并清理旧物。
6. **存量与增量隔离（Ratchet 棘轮原则）**：
   - **增量严守、存量冻结**：新增文件与接口 100% 遵守行数阈值与 `docs/architecture.md` 单向依赖 DAG；存量 23 🔴 巨石、39 处站点硬编码基线（`tools/lint_arch.py:BASELINE_ALLOWLIST`）、剩余 1 组历史运行时循环依赖（`core.cdp_hub ↔ core.cookie_sync.cdp`）与 29 处路由私有直访实行**冻结不扩增**，非专题重构任务严禁顺手修改无关存量文件。
   - **触碰存量 🔴 巨石采用「外挂式增量」**：业务改动命中既有 🔴 巨石时，严禁在巨石内净增 >50 行混杂逻辑或叠加新 Mixin；新职责独立抽至同域协作模块/Composable，巨石内仅留薄胶水调用并保持无关代码零 Diff。
   - **机械门禁（`tools/lint_modularity.py` 已接入 `tools/lint_arch.py`）**：
     - **依赖环与 DAG 分层**：校验前后端依赖单向性，阻断新增循环依赖与跨层反向导入（阶段 C 后仅冻结 `core.cdp_hub ↔ core.cookie_sync.cdp` 1 组历史运行时环）。
     - **路由层私有属性直访棘轮**：冻结存量 29 处 `core/routes/` 对 `db._*`/`srv._*` 的私有直访基线，新增立即阻断。
     - **🔴 巨石新增阻断与 +50 行净增上限**：阻断新增超阈值 🔴 文件，并限制既有 23 个 🔴 巨石相对基线的净增行数不超过 +50 行。
7. **跨层边界与公共下沉判据**：
   - 路由层（`core/routes/`）严禁新增裸 SQL（`db._get_conn()`）或直访 `db._*`/`srv._*` 私有属性，统一经目标模块公开方法（Facade）交互（由 `tools/lint_modularity.py` 机械棘轮守卫）。
   - ≥2 个插件复用的基础设施（如 CDP 客户端、本地去重索引）应下沉至 `core/` 对应子包，避免跨插件复制；非插件专属的通用基础原语不继续堆入 `core/plugin_sdk.py`（当前已 842L 🔴）。
   - `ui/src/composables/` 当前已达 34 个平铺文件（已超过 `30+` 阈值），后续新增 Composable 应按业务域归入子目录（如 `composables/detail/`、`composables/hunter/` 等），存量文件按专题分批迁移不顺手全挪。
8. **提交前 4 项模块化自检**：
   - ① Diff 零越界存量改动（未修改方案清单之外的无关文件）；
   - ② 未新增 🔴 文件，且未在既有 🔴 巨石内净增 >50 行未抽离新逻辑；
   - ③ 无新增跨层/反向导入、循环依赖、`sys.path` 篡改或 `._*` 跨模块私有直访；
   - ④ 全量受影响范围验证通过（`unittest` / `typecheck` / `test:theme` / `test:strip` / `build` / `lint_arch.py`）。

---

## 二、数据迁移与 7 天备份操作规程

1. **递增迁移脚本**：凡涉及本地存储格式、缓存结构、SQLite DB Schema（同步核对 `PRAGMA user_version` 与 `docs/contracts/storage-config-media.md`）或 JSON 配置结构变更，**必须**在 `tools/migrations/` 下新增递增编号脚本（供 `tools/apply_update.py` 执行），且脚本必须严格幂等。
2. **写前强制备份**：修改不可再生数据（插件 `.db` 数据库、用户 `config.json` / `data/app_settings.json` 等个人配置）前，**必须**调用 `tools/migrations/runner.py` 的 `create_migration_backup()` 备份至 `data/migration_backups/<时间戳>_<迁移名>/`，再通过 `.tmp` + `os.replace` 原子写回。
3. **自动清理保护期**：过期备份由 `core/server/lifecycle.py:_cleanup_expired_migration_backups_safe()`（普通启动冷启动 15s 后维护管线自动执行，与 `core/server/prewarm.py:run_background_prewarm()` 同享去重）在健康运行满 **7 天**后自动清理，**严禁**在迁移脚本或更新脚本中手动删除旧备份。

---

## 三、单文件 `@role` 职责标注规范（供机器索引提取）

新增或修改源码文件时，在文件顶部写明 1 句完整职责摘要（单行展示，建议 ≤80 字，索引按 120 字符上限自动提取并清洗换行符），供 `tools/gen_code_map.py` 自动提取至 `docs/generated/file_index.md`：
- **Python (`.py`)**：使用标准模块 docstring 首行（如 `"""跨收藏夹本地目录与 DB 原子迁移协作模块。"""`）。
- **TypeScript / JavaScript / C# (`.ts`, `.js`, `.cs`)**：文件首行写 `// @role: <核心职责摘要>`。
- **Vue 单文件 (`.vue`)**：文件首行写 `<!-- @role: <核心职责摘要> -->`。
- **存量兜底表消减（`tools/file_roles_legacy.json`）**：该表仅用于为 118 个尚未补写原生标注的历史文件兜底（`docs/generated/file_index.md` 因而显示 `Missing role: 0`），只允许缩减不允许新增；凡修改到表中列出的历史文件时可顺手补写原生 docstring/`@role` 并从表中删除该条（可用 `python tools/lint_arch.py --strict-roles` 校验）。
