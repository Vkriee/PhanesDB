# PhanesDB 专项工程约束与防短视手册

> 本文件是 `.agents/rules/AGENTS.md` 的配套按需领域参考，用于沉淀**按场景触发的工程自检清单**、**历史深坑提炼出的专项硬约束**与**故障注入测试参考**。
> **使用方式**：无需每次全量通读，按任务命中的业务域（如网络下载、并发队列、持久化、前端状态、插件解耦）按行号局部加载对应章节并严格执行；后续踩到高复发或高成本的新坑时，按文末模板追加沉淀，避免把 `.agents/rules/AGENTS.md` 堆成零散补丁清单。

---

## 一、工程防短视自检清单（按场景触发）

在提交中大型改动方案（L2）前，针对本次任务命中的维度逐项自检：

### 1. 网络 / 爬虫 / 下载 / 外部协议
- **超时分级**：区分建连超时（ConnectTimeout）与读流/响应超时（ReadTimeout），避免死节点长时间占满并发槽。
- **大体积与流式安全**：大文件必须流式读写并控制内存峰值，考虑中途断连后的断点续传与进度保留。
- **短时效资源调度**：含过期时间的签名直链、一次性 Token、短时效重试任务必须优先消费，禁止塞入长 FIFO 队尾饿死过期。
- **外部协议零篡改**：第三方签名 URL、查询参数、Cookie 字段默认原样透传，仅在实测失败时按阶梯降级重试。
- **错误分级**：明确区分可重试错误（瞬时超时、5xx、429 退避）与不可重试错误（404、登录失效、内容已删），避免无效死循环或误杀正常节点。

### 2. 并发 / 队列 / 异步生命周期
- **显式取消与快撤**：全面处理用户主动停止（`STOP`）、页面切换（`AbortController`）、组件卸载与客户端断连，确保后台任务与在途 I/O 能及时收口且不丢已落盘状态。
- **防竞态与重入**：防范并发写同一资源、重复触发同一动作，以及“慢响应晚到覆盖新状态”（需用请求序号/Token 或取消旧请求隔离）。
- **背压与并发上限**：所有生产-消费队列、批量任务和并发下载必须有明确上限，防止无限积压导致 OOM 或高优任务饥饿。

### 3. 持久化 / 数据与状态一致性
- **防半成品与假入库**：媒体与关键文件必须先完整落盘、校验非空/合法后再写数据库或提交状态；覆盖写一律走 `.tmp`/`.part` + `os.replace`。
- **中断可幂等恢复**：任务在中途崩溃、断网或被强杀后，重新启动应能幂等跳过已完成项并安全续做未完成项，不产生重复脏记录或孤儿文件。
- **跨端/多窗口状态一致**：涉及收藏、删除、配置、缓存或入库状态变更时，确认前端局部缓存、数据库与 WebSocket 多窗口广播同步一致，不留陈旧快照。
- **严禁裸文件拷贝与跨目录元数据串写**：`core/` 与 `plugins/`（`core/plugin_sdk.py` 除外）严禁裸调 `shutil.copy`/`copy2`/`copyfile`/`copytree`（由 `tools/lint_arch.py` 的 `no-raw-file-copy` 门禁机械拦截，仅支持 `# noqa: raw-copy` 单行显式豁免），统一使用 `atomic_link_or_copy`、`atomic_link_or_copy_tree`（严禁 NTFS Junction/Symlink）或 `atomic_promote_file`；双目录共存场景下入库与全盘重扫须按 `group_type` 限定跨 `creator_id` 迁移并隔离 sibling 归属私有键，且回收站拦截必须置于 `UPDATE/INSERT creators` 之前防写入孤立创作者行。

### 4. 百万级规模 / 资源与性能边界
- **警惕冷启动与热路径退化**：严禁在冷启动主路径、列表分页、缩略图读取等高频路径引入全表扫描、逐文件同步磁盘 `stat` 或阻塞事件循环的同步重计算。
- **内存与句柄有界**：长驻内存缓存（LRU、去重索引、日志缓冲）必须有容量上限或淘汰策略；定时器、事件监听器、文件/网络句柄必须成对清理。
- **警惕隐性复杂度**：批量处理万级条目时检查是否存在 $O(N^2)$ 字符串/数组拼接、重复正则编译或逐条开事务提交。
- **接口层**：必须支持区间查询、分页或游标拉取，禁止无上限返回全量列表。
- **UI 强相关可预计耗时操作必须方案前置应对**：评审方案时须显式代入「百万行大库 + 冷盘首次启动 + 后台重 I/O 并发（如 AI 打标/扫盘）」三类最坏场景，提前落实磁盘快照 + SWR、覆盖索引、独立并发池、分阶段耗时埋点或异步解耦，禁止先上线再打补丁。

---

## 二、网络下载器与 CDN 流式传输专项约束

> 沉淀自多站点媒体下载器与抖音等大体积视频 CDN 实战，凡涉及下载器（`core/creeper/`）及各插件媒体下载管线时**必须严格遵守**：

1. **大文件流式下载与断点续传约束**
   - 流式下载遇中途断连（`RemoteProtocolError` / 超时）严禁直接删除 `.part` 从 0 重下，必须保留已落盘进度并通过 `Range: bytes=N-`（配合 `If-Range`）断点续传。
   - 读取流时必须逐包接收并自管写盘缓冲、在 `finally` 刷盘（严禁依赖 `aiter_bytes(chunk_size=N)` 内部缓冲导致中断丢字节）。
   - 面向大体积视频 CDN 时默认关闭 HTTP/2（走独立 TCP 并发），避免单连接限速与断连连坐。

2. **短时效/签名直链零囤积与零篡改约束**
   - 302 解析出的短时效直链及备用节点回退请求必须**队首优先入队（`front=True`）立刻下载**，严禁塞回 FIFO 队尾被前置解析任务饿死过期。
   - 对已签名的重定向直链默认原样透传查询串，仅在实测失败（403 / 非媒体 `Content-Type`）时按阶梯降级重试（去 `Referer` → 补参数 → 切备用线路/节点），严禁无条件改写签名 URL。

3. **坏节点快切与短期熔断约束**
   - 下载器必须区分 **0 字节建连失败（`ConnectTimeout` / `ConnectError`）** 与传输中断，严禁让死节点按全量超时/重试次数霸占并发槽。
   - 对 CDN 节点应收紧建连超时并限制 0 字节建连重试（≤1 次），辅以进程级坏域名短期熔断（60s 内连续建连失败即冷却 120s、命中 0s 快切备用线路，仅在无备用节点时保底放行防误杀）。

---

## 三、Core ↔ Plugins ↔ UI 低耦合开发守则

> 沉淀自 Core ↔ Plugins ↔ UI 三阶段解耦改造，凡涉及新增站点插件、扩展插件配置/能力或修改 `core/` / `ui/src/` 跨站点路径时**必须严格遵守**：

1. **零站点名分支红线（Capability / Hook 替代 `if source ==`）**
   - `core/` 与 `ui/src/` 中严禁新增按站点名分发的代码（如 `if source == "xxx"`、`pluginId === "xxx"`；一等内置子系统 `hunter` 除外）。
   - 任何站点差异只允许通过两种出口表达：**声明式能力配置**（`manifest.json`）或**站点协议 Hook**（`plugins/<id>/core_hooks.py`）。

2. **单一事实来源（严禁前后端双份规则）**
   - 站点 URL 正则解析、账号/ID 提取、Cookie 校验、收藏夹角色判定与在线操作等协议逻辑，**只允许在插件侧实现一份**。
   - 前端只负责调用统一接口（如 `POST /api/plugins/{id}/resolve-targets`）与按 `manifest` 渲染，严禁在 `ui/src/` 中复制第二份站点正则或重复校验规则。

3. **声明式配置必须带安全默认值（Manifest-First）**
   - 新增外链模板（`urls`）、扫盘/入库行为（`SourceCapabilities`）、在线取消收藏弹窗选项（`online_unfav_ui`）或目标列表展示参数（`target_ui`）时，优先扩展 `manifest.json` 的可选字段，由后端 `SourceCapabilities` 与前端 `pluginRegistry` 统一读取。
   - 所有新增字段必须缺省可安全回退，保证未声明该字段的旧插件或最小新插件零报错运行。

4. **严格依赖方向与包隔离（`core` 绝不反向依赖 `plugins`）**
   - 依赖方向只允许 `plugins → core`；父进程调用轻量站点逻辑只能经 `core/plugin_manager/hook_loader.py` 按 PEP 420 命名空间包 `plugins.<id>.core_hooks` 惰性加载。
   - 严禁向全局 `sys.path` 注入插件目录，严禁在 `core/` 中静态 `import plugins.*`；单个插件 Hook 导入或运行异常必须隔离降级，绝不拖垮主后端或其他插件。

5. **严禁指向具体站点的静默默认值**
   - 跨模块传递 `source` / `plugin_id` 必须显式必填（缺参直接报错），严禁写 `source or "twitter"` 等指向特定站点的隐式回退，彻底杜绝静默跨库污染。

6. **用“新增站点零改动”守门，同时防止过度抽象**
   - **合入自检尺**：涉及插件相关改动时先反问——“明天接入新站点（如 B 站 / 微博）时，是否需要改 `core/` 或 `ui/src/`？”若需要，说明抽象位置放错了。
   - **防过度解耦**：仅对多站点共性能力做抽象；如 `hunter` 这类独立产品形态的一等子系统保持独立模块，不为了形式统一硬塞进扭曲的通用接口。

---

## 四、故障注入测试参考清单（防“200 OK 假绿”）

编写或修改下载器、队列调度、状态机、DB 入库及外部协议解析测试时，按改动范围至少挑选 **2~3 类真实故障路径**补齐离线回归用例：

| 改动类型 | 推荐覆盖的故障注入场景 |
| :--- | :--- |
| 下载器 / 流式传输 | 传输中途抛 `RemoteProtocolError` 或超时后校验 `.part` 已刷盘字节不丢且携带 `Range` + `If-Range` 续传；服务端忽略 `Range` 返回 `200` 时安全重建 |
| CDN 路由 / 直链调度 | `ConnectTimeout` 触发 0 字节快切与域名短期熔断；无备用节点时保底放行；302 短时效直链 `front=True` 队首优先；403/非媒体响应触发阶梯降级 |
| 爬虫子进程 / 状态机 | 运行中途收到 `STOP` 时已落盘事件不丢失且不写半成品；空页/重复游标/限流 429 退避；脏字段或缺失字段不导致整批崩溃 |
| 插件扩展与跨端解耦 | 多插件 Hook 同名模块（`config`/`parser`）零 `sys.modules` 污染；单插件 `core_hooks.py` 语法/导入异常不阻断启动；最小 mock 插件仅凭 `manifest.json` 完成发现/扫盘/入库；子进程 RPC 遇强杀/超时不泄露 Future |
| 数据库 / 迁移 / 缓存 | 跨源同 ID 不串库（`(source, id)` 隔离）；重复入库与迁移脚本幂等重跑；磁盘文件缺失/损坏时不产生假入库记录 |
| 前端异步列表与交互 | 快速切换目录/视图时旧请求晚到不覆盖新状态（`AbortController`/代际校验）；接口报错/空数据时 UI 可恢复不卡死 |

---

## 五、后续专项经验沉淀模板

### 1. 主题 Token 化与静态颜色门禁防回流
- **触发场景**：新增或修改任何前端样式（`ui/src`、`ui/index.html`）、插件界面/清单（`plugins/*`）或 C# 宿主颜色代码（`host/*.cs`）。
- **硬约束**：业务代码严禁出现字面量色值（`#hex`/`rgb()`/`hsl()`/`oklch()`/具名色），仅放行 `transparent`/`currentColor`/`inherit` 与 `tokens.css`/`tokenRegistry.ts`/`theme/presets/*`/`host/ThemeDefaults.cs` 定义处白名单；`tokens.css` 与 `tokenRegistry.ts` 必须双向一致，所有 `var(--x)` 必须在注册表、系统变量或本文件局部定义中存在，由 `tools/lint_arch.py`（`tools/lint_colors.py`）机械阻断。
- **根因教训**：靠人工 Review 极易出现旧色回流、`var(--typo)` 拼写错误静默无色、或 `tokens.css` 与设置面板注册表脱节；局部动态序列化器（如 `` `rgba(${r},...)` `` 与 `Color.FromArgb(255, r, g, b)`）及同文件动态布局变量（如 `--prog`）须由解析器精准区分，严禁通过加业务文件白名单绕过门禁。
- **验证要点**：`tests/test_lint_arch.py` 故障注入覆盖 6 类违规注入、零基线全仓拦截（历史基线已于阶段 4 清零移除）与 `tokens.css` ↔ `tokenRegistry.ts` 不同步阻断。

### 2. 本地 AI 打标子系统：推理隔离与统一 `.venv`
- **触发场景**：修改 `core/tagger/{worker_proc,worker_client,job_manager,pipeline}.py`、新增推理引擎或批打标阶段时。
- **硬约束**：ONNX 推理必须跑在隔离推理子进程（NDJSON-RPC，默认复用项目 `.venv` 解释器，统一安装于 `requirements.txt`），主进程内严禁 `import onnxruntime` 做批推理；子进程启动即 `lower_process_priority`（BELOW_NORMAL + 低 I/O），降级未生效必须写 stderr 告警并经 `status.priority` 暴露，禁止静默吞掉；批间 pacing 让步，UI 忙时加大让步；SQLite 微批事务与 WS 进度（`job_manager` 0.6s 合并）必须节流，禁止逐条广播。
- **根因教训**：抢占 WebView2/DWM 的 GPU 与磁盘会直接表现为 UI 卡顿；吞异常会让 P0 护栏悄悄失效；拆分独立 `.ai_venv` 易导致 `pip install -r` 与运行配置错位。
- **验证要点**：`tests/test_ai_tagger_worker.py`、`tests/test_ai_models_and_jobs.py`、`tests/test_ai_tagger_pipeline.py`；故障注入覆盖子进程崩溃、取消、模型缺失与旧 `.ai_venv` 回退。

### 3. 模型切换增量升级口径一致
- **触发场景**：修改模型切换、覆盖率统计或 `wd_model` 增量升级判定时。
- **硬约束**：待升级口径必须全局一致（`wd_done == 0 OR wd_model != active_wd_model`，空 `wd_model` 同样视为待升级），统计接口与批打标管线不得各写各的。
- **根因教训**：统计与执行口径不一致会让文件夹统计与实际重打数量对不上。
- **验证要点**：`tests/test_ai_model_switching.py`。

### 4. 缩略图线程池隔离、可中断异步视频编码与断连感知
- **触发场景**：修改 `core/routes/context.py`、`core/routes/media.py`、`core/thumbs/{encoders,service}.py` 或新增高频媒体/子进程端点时。
- **硬约束**：
  1. 客户端断连判定必须经 `RequestContext.is_disconnected()` 同时检查 `writer.is_closing()`、`transport.is_closing()`（`transport is None` 不可判为断连）以及 `reader.at_eof()` / `reader._exception`。
  2. 视频缩略图异步编码必须走 `asyncio.create_subprocess_exec` + 50ms 轮询 `abort_check` 与单次超时上限（`4.5s`），绝不占用线程池；中止/超时/异常时遵循 Windows 清理顺序铁律——**先 `proc.kill()` 并 `await` 等待退出释放文件句柄，再 `os.remove(tmp_path)`**。
  3. `ThumbnailService` 必须使用独立 `_cache_executor`（4 线程）与 `_image_executor`（`eff_workers` 线程）彻底脱离 Python 默认 `ThreadPoolExecutor`；视频任务固定先取 `_video_sem` 再取 `_sem`（严禁反向嵌套）；`_inflight` 去重按等待者引用计数管理，仅当全部等待者断连时才取消后台编码；`_store.put()` 置于并发槽之外执行。
- **根因教训**：Windows `ProactorEventLoop` 下优雅 FIN 断连不会立即令 `writer.is_closing()` 为 `True`；同步 `subprocess.run(ffmpeg)` 既不可中断又会与 `/api/works`、缓存读取抢占默认线程池，快速切换含大量视频的大目录时少数慢视频即可饿死整个后端并留下临时 `.webp` 句柄残留。
- **验证要点**：`tests/test_thumb_priority_and_cancel.py`（覆盖优先级 LIFO 剪枝、慢子进程 `< 500ms` 秒杀与零残留、双等待者竞态与全断连取消、视频槽占满隔离与写回离槽、真实 `127.0.0.1` FIN/RST 断连检测）。

### 5. ONNX 动态 batch 推理与静态 `batch=1` 自动降级护栏
- **触发场景**：修改 `core/tagger/worker_proc.py`、`core/tagger/engines/tagger.py` 或新增 `max` 档位 / 新 ONNX 模型推理路径时。
- **硬约束**：`max` 档位使用 0ms 让步、绕过 `ui_busy` 并优先批量调用 `predict_batch`；必须校验输出长度与输入 chunk 一致，捕获 shape/batch 异常后将对应 `model_id` 记入 `_static_batch_one_models` 降级集合，并对当前 chunk 逐张回退 `predict_media`，严禁直接报错丢图或整批失败。
- **根因教训**：部分导出的 WD14/ONNX 模型输入第 0 维固定为静态 `batch=1`，无降级护栏时切到 `max` 批量推理会触发运行时 shape mismatch 导致整微批打标失败。
- **验证要点**：对静态 `batch=1` 模型/mock 抛 shape 异常时，确认当批结果零丢失且后续批次自动跳过 `predict_batch` 走逐张推理。

### 6. 新入库自动打标必须等待单作品全部媒体落盘完成
- **触发场景**：修改 `core/tagger/auto_tagger.py`、爬虫入库事件联动或任何基于 `works_batch` / `file_saved` 触发后台 AI 推理的逻辑时。
- **硬约束**：触发打标前必须通过 `is_work_download_complete()` 全部四重校验——① `extra_metadata_json.download_completed` 不得显式为 `False`；② `media_files` 记录数不得少于 `works.media_count`；③ 所有目标磁盘文件必须真实存在且字节数 `> 0`；④ 不得存在 `.part` / `.tmp` 临时未完成文件。严禁边下载边打标。
- **根因教训**：边下边标会造成多图作品只标部分分页、误读截断/半成品临时文件或触发无效推理重试，污染覆盖率统计与标签一致性。
- **验证要点**：回归覆盖 `download_completed=False`、缺页、0 字节文件与 `.part`/`.tmp` 临时文件场景，确认均被暂缓重试而不会提前进入推理队列。

### 7. AI 打标运行中热切档、预取拷贝、DirectML 长条漫切片与全库快照节流
- **触发场景**：修改打标调度/Pacing 热切换、推理预取与图像预处理、DirectML 长条漫切片推理或全库任务状态刷新逻辑时。
- **硬约束**：
  1. 运行中 Pacing 不得被启动快照冻结，热切档须携带单调递增 `pacing_seq` 并在消费/回写侧丢弃过期序号，防旧响应回滚新档位。
  2. 预取线程池须长驻复用，严禁每批重建销毁；静态图预处理避免多余全图拷贝。
  3. DirectML 长条漫切片须限制单次切片张量数上限，双缓冲流水线遇取消须完成帧同步收口后释放资源。
  4. 全库任务严禁每 chunk 重刷全量快照，切档等控制操作不得误刷覆盖率统计。
- **根因教训**：上述任一违例都会导致热切档失效或状态回弹、吞吐抖动与内存拷贝飙升、DirectML 张量超限/取消悬空引用，以及全库批打标期间主线程与 DB/WS 被高频重刷拖垮。
- **验证要点**：回归覆盖 Pacing 乱序 `pacing_seq` 拦截、长驻预取池复用、长条漫切片上限与取消同步、以及 chunk 期间快照节流与切档不误刷覆盖率。

### 8. ONNX FP16 混精度校验降级与 2 深度跨 RPC 预取取消语义
- **触发场景**：修改 `core/tagger/engines/fp16_convert.py`、`core/tagger/engines/tagger.py`、`core/tagger/worker_{client,proc,ipc}.py` 或 `core/tagger/{pipeline,library_job}.py` 时。
- **硬约束**：
  1. FP16 转换仅白名单化重算/搬运/安全逐元素算子，Norm/Softmax/Sigmoid/Div/Resize 等强制留 FP32；3 组确定性探针校验须先释放 FP32 会话再载 FP16（防双份显存 OOM），通过后原子落盘 `*.fp16.onnx` 与 `*.fp16.meta.json`，失败清理 `.tmp` 并记入进程失败缓存回退 FP32。
  2. 运行时 FP16 推理捕获非 shape 异常或输出出现 NaN/Inf 时，必须释放 FP16 会话、重载原 FP32 模型并原地重试当前批，禁丢图或向调用方静默吐脏分；`CPUExecutionProvider` 始终丢弃 FP16。
  3. 推理 IPC 经 `AsyncStdoutDispatcher` 解耦读写锁支持 2 深度跨 RPC 预取重叠；任一在途调用取消时须按 `(proc, epoch)` 语义安全回收/重建子进程，防止残留迟到帧污染后续请求，热切 `fp16_enabled` 若子进程未确认回显则触发重启。
  4. `v2` 采用连续 FP16 机身（避免百级 `Cast` 节点切碎图并撕裂 DirectML 3D 队列引发桌面卡顿/挂死）；探针校验改由 CPU 跑 FP32 基准，并直接复用单次 DirectML FP16 会话以避免重复冷建。
  5. FP16 冷加载期须临时降低子进程 CPU 优先级以保障桌面交互响应，并为 FP16 首次编译/加载配置 `240s` 宽限超时。
- **根因教训**：全量粗暴降 FP16 会引发溢出/NaN 与阈值漂移，并发加载双会话易触发 OOM，单锁串行 RPC 无法掩盖预处理与 GPU 推理延迟，而取消后不隔离子进程 epoch 会导致响应错位。
- **验证要点**：`tests/test_ai_fp16_convert.py`、`tests/test_ai_tagger_worker.py`、`tests/test_ai_tagger_pipeline.py`（覆盖白名单保留、双会话释放顺序、运行时 NaN 回退 FP32、2 深度预取与取消重建）。

### 9. 按模型/精度删标保护与建索引前幂等补列
- **触发场景**：修改 `core/db/ai_tag_purge.py`、`core/db/schema.py`、`core/routes/ai_tagger_library.py` 或迁移 `035_ai_wd_precision.py` 时。
- **硬约束**：删标仅清空目标族字段，须保护同行另一族 Face/WD 状态与 `rating_locked=1`；混页作品有剩余 `wd_done=1` 页时须重聚合 `ai_work_tags` 并刷新 FTS；接口须与打标/阈值刷新任务互斥返回 `409`；`executescript(SCHEMA_SQL)` 建新列索引前须先幂等 `ALTER TABLE` 补列（旧库 `wd_done=1` 回填 `'fp32'`）。
- **验证要点**：`tests/test_ai_tag_purge.py` 与 `tests/test_ai_tagger_db.py`（覆盖跨族/锁保护、混页重聚合、互斥 `409` 与旧库幂等迁移）。

### 10. 批量 FTS5 同步、集合化删标与无环 DAG
- **触发场景**：修改 `core/db/fts_batch.py`、`core/db/ai_tag_ops.py`、`core/db/ai_tag_purge.py` 或 AI 标签库覆盖率统计查询时。
- **硬约束**：
  1. 批量 FTS5 同步采用 `json_each(?)` 集合预取 + 批内词典缓存 + 同事务 `executemany("DELETE FROM works_fts WHERE rowid = ?")` / `executemany("INSERT ...")`；严禁对 FTS5 虚表用 `WHERE rowid IN (SELECT ...)`（退化全表扫描），严禁逐作品微批提交放大 HDD WAL checkpoint。
  2. 集合化删标与双写消除：`media_ai_state` 须按 sibling 标记直接分流 `DELETE` / `UPDATE`（禁先 `UPDATE` 再 `DELETE`）；无剩余页作品用 `DELETE FROM ai_work_tags ... RETURNING work_id`（必须 `fetchall()` 读尽游标）收集脏 ID，仅对实际丢标作品同事务同步 FTS；覆盖率统计用 `COUNT(DISTINCT CASE WHEN ...)` 合并扫描并在空族时短路跳过 `GROUP BY`。
  3. 模块无环 DAG：独立批量 FTS 模块 `core/db/fts_batch.py` 禁反向导入 `ai_tag_ops`、`ai_tag_purge` 或 `schema`。
- **验证要点**：`tests/test_ai_tag_purge.py`、`tests/test_ai_tagger_db.py` 与 `tools/lint_arch.py`（核验批量 FTS、集合化删标、空族短路及无循环依赖）。

### 11. 前端强相关可预计耗时操作的前置策略与跨重启快照护栏
- **触发场景**：设计或改造任何与前端 UI 体验强相关的可预计耗时操作（冷启首次交互、全库聚合/词库构建、全文检索、目录切换、批量操作、重解码或外部模型/API 请求）时。
- **硬约束**：方案阶段必须量化最坏耗时并前置落地组合护栏——① 持久化磁盘快照 + SWR 实现跨重启零 SQL 水合（如 AI 词库 `nl_vocab_snapshot.json` 将冷启查询 `38.6s` 降至 `0~2ms`），热路径只读内存/快照；② 为高频聚合与过滤配齐覆盖索引，冷启动 15s 窗口后优先补建缺失索引；③ 校验 SQLite 变更戳时须防空 `-wal`（0 字节）`mtime` 抖动误判失效；④ 重建/重算任务放入独立有界线程池并后台错峰执行，脱离默认线程池与 UI 请求通路；⑤ 关键阶段内置分阶段耗时埋点，便于线上定位退化点。
- **根因教训**：以小库秒返假设上线会在百万级大库、冷盘首次启动及后台 AI 打标/扫盘并发 I/O 下暴露数十秒阻塞；空 `-wal` 的 `mtime` 刷新会误触发全量缓存重建，未隔离线程池则会拖垮其他 API 与界面交互。
- **验证要点**：回归覆盖跨重启冷启直接命中磁盘快照（零重 SQL）、空 `-wal` 不误触发失效重建、并发重 I/O 下独立池隔离不饿死主通路，以及覆盖索引与分阶段耗时日志生效。

### 12. 横向画廊数据集重置锚点（防头部 prepend 闪屏弹回）
- **触发场景**：修改 `useSpatialRailLayout.ts`、`SpatialMasonryRail.vue` 或任何带缓存与滚动位置恢复的虚拟列表/画廊组件时。
- **硬约束**：严禁仅以 `items[0]` 作为数据集切换的重置锚点；必须采用多样本锚点交集判定（如前 16 项集合与新列表无任何交集时才清空 LRU/缩略图已加载态并重置 `scrollLeft`），且显式 `scrollKey` 变更时才强制复位滚动位置。
- **根因教训**：爬虫增量入库或实时刷新在列表头部 `prepend` 新作品时，`items[0]` 发生变化会被误判为“切换了全新数据集”，导致整屏清空缩略图状态、闪骨架并强行弹回 `scrollLeft = 0`。
- **验证要点**：运行 `npm.cmd run test:spatial-rail` 与 `npm.cmd run test:rail-drag`，核对头部新增条目时既有图片不重闪、滚动位置保持稳定。

### 13. 后台实时推送与总览刷新的签名门禁（防 UI 闪烁与计数截断）
- **触发场景**：处理 WS `work_ai_updated`、`overview_snapshot`、`library_updated` 或调用 `scheduleRefreshOverview` / `refreshOverview` 时。
- **硬约束**：禁止无条件 `refreshTick++` 触发全站视图硬重载；总览与创作者树须先比较结构签名（`summarySignature` / `creatorsTreeSignature`）有实质变化才替换引用与递增 `refreshTick`，`work_ai_updated` 走局部标签补丁更新（仅在内容分级过滤激活时节流静默刷新总览）；静默 SWR 刷新须保留原请求耗时展示与已加载分页长度，禁止闪回空态或截断至首屏页长。
- **根因教训**：后台自动打标或重复 `scheduleRefreshOverview` 无差别递增 `refreshTick`，会令搜索流反复重置 `elapsedMs`、闪现加载骨架并把已下拉展开的作品列表截回首页。
- **验证要点**：核对 `useRealtimeSync.ts`、`useAppBootstrapAndNav.ts` 与 `useWorksStreamLoader.ts` 在无统计变化的推送下不触发 `refreshTick++`，且静默刷新保持原 `elapsedMs` 与已加载条目数。

### 14. 懒加载浮层须配一次性黏性 `v-if` 门控
- **触发场景**：在 `SpatialAppHost.vue`、`App.vue` 等根容器中使用 `defineAsyncComponent` 拆包非首屏重型居中浮层（如设置弹窗、哈基米舞台、壁纸气泡、详情页）时。
- **硬约束**：不得仅向异步组件绑定 `:open="isOpen"` 而不加 `v-if` 挂载门控；必须配合一次性黏性标记（如 `v-if="mountedOverlays.settings || settingsOpen"`，首次打开置 `true` 后常驻以保留关闭动画与状态），避免首帧渲染时立刻触发异步 chunk 拉取。
- **根因教训**：Vue 只要在模板中无条件渲染了 `defineAsyncComponent` 节点（即便内部 `v-show`/`:open="false"`），就会在冷启动期提前发起网络/解析请求，彻底抵消拆包瘦身收益。
- **验证要点**：`npm.cmd run build` 核对主包 `index-*.js` 已剥离重型浮层依赖，首屏冷启动阶段不提前下载未打开浮层的异步 chunk。

### 15. 大库 HDD 词库冷建限时回退、可中断关闭与 LLM 取消竞速
- **触发场景**：多 GB 大库（尤其 5400 RPM HDD）冷启动/词库缓存缺失期执行 AI 搜图、全库聚合或退出关闭数据库连接时。
- **硬约束**：
  1. 词库缺失 `idx_ai_work_tags_vocab_cover` 时用 `FROM ai_work_tags AS awt NOT INDEXED`（注意 SQLite 语法为 `AS awt NOT INDEXED`，严禁 `NOT INDEXED AS awt`），杜绝退化选 `idx_ai_work_tags_tag_score` 触发海量 4KB 随机回表；
  2. 冷建词库设等待预算（`1.8s`），超时不取消后台构建但立刻切换 `LiveProbeVocab` 走 O(1) 索引点查 `LIMIT 1`（排除回收站与按活跃阈值校验）响应用户请求；
  3. 所有长 SQLite 聚合挂载 `set_progress_handler` + 活跃连接跟踪，退出时按 `vocab_index.close()` → `db.close_all()`（先 `interrupt()` 再 `close()`）且通过 `asyncio.to_thread` + 超时执行，`app_host.py` 在 `server.stop()` 之前预先挂载退出看门狗（并覆盖 `--server-only`）；
  4. LLM 非流式接口剔除 `extra_body` 中的 `stream`/`stream_options`，并发 `cancel_event` 竞速即时取消，HTTP 路由使用 `ctx.is_disconnected()`（兼容 Windows Proactor FIN/RST），前端 `api.nlTagSearch` 配 `95s` 超时区分 `TimeoutError` 与 `AbortError`。
- **根因教训**：5.52GB HDD 库缺失快照时直接同步死等全量聚合叠加无覆盖索引随机回表，会把 `POST /api/search/nl-tags` 卡住十数分钟；且同步 `conn.close()` 在事件循环线程被 C 层查库互斥锁阻塞，令 `wait_for(25s)` 与退出看门狗双双失效、进程关窗后残留持续读盘。
- **验证要点**：`tests.test_nl_tag_search`（冷库限时回退 `LiveProbeVocab`、`EXPLAIN QUERY PLAN`、`close()` 中断、总预算超时）、`tests.test_nl_search_cancel`（剔除流式参数、即时取消、Proactor 断连探测）、`tests.test_host_lifecycle`（慢查库 `close_all` 中断、非阻塞 `stop()`、预热先补索引）。

### 16. 视频容器类型错配（Twitter `animated_gif` `.mp4` 误记 `media_type='gif'`）与缩略图禁直出裸流
- **触发场景**：修改插件媒体解析/入库（`ingest_helpers.py`）、`core/media_probe.py`、`core/thumbs/service.py`、`core/routes/media.py`（`/api/thumb/`）、数据迁移或前端 Spatial 缩略图传输层（`spatialThumbTransport.ts`）时。
- **硬约束**：严格执行五层纵深防御——① 源头（`plugins/twitter/graphql_parser.py`、`media_pipeline.py`）对 `.mp4` 等视频容器统一标 `'video'`；② 入库/探测/读时自愈（`core/db/ingest_helpers.py`、`core/media_probe.py`、`core/plugin_manager/event_processor.py`、`core/db/queries_detail.py`）按容器扩展名强制归一化 `'video'` 并按需重探测；③ 缩略图服务（`_run_thumb_job`）与 `/api/thumb/` 路由按 `classify_media_ext` 兜底走异步 FFmpeg，严禁对视频容器走 Pillow 或调用 `ctx.stream_file` 裸流回退，主路径与回收站分支统一返回 `no-store` 视频兜底海报；④ 历史库通过 `tools/migrations/041_fix_video_container_media_type.py` 备份后幂等修复；⑤ 前端 `fetchSpatialThumbWithSignal` 校验 `Content-Type` 必须为 `image/*`，遇非图片响应执行一次 `cache: 'reload'` 穿透过期 HTTP 缓存，仍非法则抛错拒入 LRU。
- **根因教训**：Twitter `animated_gif` 实际落盘 `.mp4` 却被标为 `media_type='gif'` 后，`_run_thumb_job` 误派给 Pillow 抛 `UnidentifiedImageError`，`/api/thumb/` 异常兜底又因 `media_type != 'video'` 误调 `stream_file` 向 `<img>` 返回 `200 video/mp4` 裸流并被 WebView2 磁盘缓存 `max-age=3600` 污染，最终在画廊渲染出无图无角标的空卡片。
- **验证要点**：`tests/test_video_container_media_type_fix.py`（含冷缓存 `.mp4` 误标 `'gif'` 故障注入、回收站兜底与迁移 `041` 幂等/备份校验）、`tests/test_twitter_media_filter.py` 与 `ui/src/composables/spatial/__tests__/spatialThumbTransport.test.ts`。

当在实战中发现**通用、隐蔽或高复发风险**的新坑时，按以下精简结构追加到本文件对应章节（控制篇幅，只写可执行的硬约束与验证点）：

```markdown
### N. <专项主题名称>
- **触发场景**：涉及哪些模块或外部条件时必须触发。
- **硬约束**：明确“必须做什么 / 严禁做什么”以及关键阈值或机制。
- **根因教训**：一句话说明如果不遵守会在真实环境出现什么故障。
- **验证要点**：离线测试或回归检查如何证明该约束已落实。
```
