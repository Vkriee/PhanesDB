# C# 宿主 / 启动参数 / 多窗口通信契约

> **对应实现**：[启动器.pyw](../../启动器.pyw)、[app_host.py](../../app_host.py)、[core/host_lifecycle.py](../../core/host_lifecycle.py)、[host/PhanesDBHost.cs](../../host/PhanesDBHost.cs)、[core/autostart.py](../../core/autostart.py)

---

## 一、`app_host.py` 启动参数契约

| 参数 | 类型 | 说明 |
| :--- | :--- | :--- |
| `--server-only` | flag | 仅启动 HTTP + WebSocket 核心后端，不拉起 `PhanesDBHost.exe` |
| `--standalone` | flag | 强制独立实例启动，跳过 `data/runtime.json` 复用探测 |
| `--autostart` | flag | 由 Windows 开机自启动注册表项传入；若同时开启 `preferences.silent_start` 则触发静默启动。只要 `--autostart` 或 `--silent` 任一为真（`args.autostart or start_silent`），`app_host.py` 即启动 8s 延迟后台预热 `start_background_prewarm(delay_sec=8.0)` |
| `--silent` | flag | 强制主窗口静默启动至系统托盘并在后台初始化 WebView2，同时触发 8s 延迟后台预热 |
| `--port <int>` | int | 指定 HTTP 端口（`0` 为自动分配空闲端口） |
| `--ws-port <int>` | int | 指定 WebSocket 端口（`0` 为自动分配空闲端口） |
| `--no-auto-scan` | flag | 启动时不自动后台增量扫描本地媒体库 |

---

## 二、Windows 开机自启动契约 (`core/autostart.py`)

- **注册表位置**：
  - 启动命令：`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`（值名 `PhanesDB`）
  - Windows 10/11 放行态：`HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run`（值名 `PhanesDB`，`REG_BINARY` 12 字节：启用写入 `02 00 ... 00`，关闭时同步删除）
- **值内容**：优先 `"<PROJECT_ROOT>\PhanesDB.exe" --autostart`；若根目录缺少 `PhanesDB.exe` 则回退 `"<pythonw.exe>" "<PROJECT_ROOT>\app_host.py" --autostart`。
- **有效性与对账规则**：
  - `is_autostart_enabled()` 同时校验 `Run\PhanesDB` 指向当前 `PROJECT_ROOT` 下真实存在的入口、携带 `--autostart`，且未被 `StartupApproved\Run` 禁用（首字节为偶数）。
  - `GET /api/bootstrap` 与 `GET /api/settings` 实时对账 `is_autostart_enabled()` 同步 `preferences.auto_start`；用户在设置页切换 `preferences.auto_start` 并调用 `POST /api/settings` 时立即写入/移除注册表并读回核验，将实际生效状态写回 `app_settings.json` 并广播前端。
  - `PhanesDB.exe` 在 `--autostart` 模式下，只要 `.venv\Scripts\pythonw.exe`、`app_host.py`、`ui\dist\index.html` 与 `host\PhanesDBHost.exe` 均已就绪，即直接无黑框拉起 `app_host.py --autostart`，跳过 `requirements.txt` 哈希检查以避免开机断网阶段触发引导器阻塞。

---

## 三、`PhanesDBHost.exe` CLI 参数与编译契约

### 1. 命令行参数

| 参数 | 说明 |
| :--- | :--- |
| `--url <url>` | 目标前端 URL（主窗口：`http://127.0.0.1:<port>/`；副窗口：`http://127.0.0.1:<port>/?secondary=1`） |
| `--data-dir <dir>` | WebView2 `userDataDir`（默认 `data/webview2_profile/`） |
| `--bounds-out <path>` | 窗口几何状态输出 JSON 路径（仅主窗口传入 `data/window_bounds.json`；副窗口不传） |
| `--icon <path>` | 窗口与托盘图标路径（`host/phanesdb.ico`） |
| `--theme-config <path>` | 全局主题配置 JSON 路径（默认 `data/config/theme.json`，未传时由 `--data-dir` 父目录推导 `<parent>/config/theme.json`）；宿主在窗体首帧创建前读取其中的 `seed` 与 `overrides`（损坏或版本不识别时自动回退 `.bak` 或 `ThemeDefaults`）以初始化窗底色、DWM 明暗标志与托盘色板，消除浅色/自定义主题首帧闪屏 |
| `--x <int>` / `--y <int>` | 初始窗口左上角屏幕坐标 |
| `--width <int>` / `--height <int>` | 初始窗口宽高（下限 `980 × 640`） |
| `--maximized` | 初始最大化（主窗口恢复用；若同时带 `--silent` 则延迟至首次唤醒显示时再最大化） |
| `--lock-maximized` | 当 `preferences.ui_layout == "spatial"` 时由 `app_host.py` 传入主窗及副窗；锁定铺满工作区的最大化态，保留自动隐藏任务栏 2px 唤醒热区，禁拖拽与边框缩窗，不覆写已有的 `data/window_bounds.json` 正常窗口坐标 |
| `--secondary` | 标记为互通副窗口：不创建系统托盘图标、关闭按钮直接退出本窗口（不隐藏托盘） |
| `--silent` | 仅主窗口有效：保持 `ShowInTaskbar = true` 不触发句柄重建，在 `SetVisibleCore` 拦截首次显示保持窗体不可见（无任务栏/Alt+Tab 图标）并提前异步初始化 WebView2 |

### 2. 编译与热替换契约
- `tools/host_compiler.py`（由 `app_host.py` 启动时调用 `ensure_host_exe()`）先检查并执行 `host/PhanesDBHost.new.exe` → `host/PhanesDBHost.exe` 无缝热替换，并在编译前同步执行两项前置保障：
  1. `ensure_app_icon()`：检查 `host/phanesdb.ico`，若缺失或旧于 `host/phanesdb.svg` / `host/build_icon.py`，自动调用 `host/build_icon.py` 原子生成多尺寸 `.ico` 并通过 `/win32icon:` 嵌入可执行文件。
  2. `ensure_theme_defaults()`：检查 `host/ThemeDefaults.cs`，若缺失或旧于 `ui/src/theme/presets/dark.json`、`ui/src/theme/tokenRegistry.ts` 或 `tools/gen_host_theme_defaults.py`，自动调用 `tools/gen_host_theme_defaults.py` 从默认预设与注册表单一真相源确定性派生并原子写入 `host/ThemeDefaults.cs`（宿主内唯一允许含出厂默认色常量的自动生成文件，由 `tools/lint_arch.py` 实时校验防漂移）。
- 根目录一键启动器 `PhanesDB.exe`（源码 `host/PhanesDBLauncher.cs`）同样由 `tools/host_compiler.py` 以 C# 5 兼容方式按需编译并嵌入图标；环境未就绪时优先以 `pythonw.exe` / `pyw.exe` 无黑框拉起 `tools/bootstrap.py` 并复用 `tools/update_window.py` 的无边框主题进度窗口（独立日志 `data/last_bootstrap.log`，5 步阶段展示与失败重试），若缺少图形脚本、`pythonw.exe` 或 `tkinter` 则自动回退命令行进度窗口（`--cli`）。`启动器.pyw` 保持同样行为。
- 若 `PhanesDBHost.exe` 缺失，或 `host/PhanesDBHost.cs` / `host/ThemeDefaults.cs` / `host/phanesdb.ico` 修改时间晚于 `PhanesDBHost.exe`，自动查找本机 Visual Studio 2022 Roslyn `csc.exe`（或系统内置 .NET Framework 4 `csc.exe`）以 `/codepage:65001` 联合编译 `host/PhanesDBHost.cs` 与 `host/ThemeDefaults.cs`（保持 C# 5 兼容，目标 `winexe` / `x64`，嵌入 `/win32icon:host/phanesdb.ico`，引用 `System.dll`、`System.Core.dll`、`System.Drawing.dll`、`System.Windows.Forms.dll`、`host/Microsoft.Web.WebView2.Core.dll`）。
- 宿主运行时优先按系统尺寸加载 `--icon` 指定的 `host/phanesdb.ico`（缺失时兜底从自身 EXE 提取嵌入图标），并在句柄创建、托盘恢复及 Explorer 重启后显式发送 `WM_SETICON`（`ICON_BIG` / `ICON_SMALL`）。

---

## 四、单后端多窗口发现与生命周期契约

### 1. `data/runtime.json` 结构
主后端启动后原子写入，退出时仅当 `pid == os.getpid()` 才删除：
```json
{
  "pid": 12345,
  "base_url": "http://127.0.0.1:54321",
  "ws_url": "ws://127.0.0.1:54322"
}
```

### 2. 二次启动发现与窗口调度流程
1. 启动 `app_host.py`（未传 `--server-only` 与 `--standalone`）时，先尝试获取按标准化项目根目录哈希命名的 Windows 跨进程单实例互斥锁（`Local\PhanesDB_App_<sha1_16>`）：
   - 若锁已被另一正在启动或运行的实例持有，则短轮询探测 `data/runtime.json` 指向的 `GET <base_url>/api/health`（超时 `0.6s`，通过 `urllib.request.ProxyHandler({})` 绕过系统代理）并请求 `POST <base_url>/api/window/new`，成功后直接退出；若等待期间原持锁进程崩溃释放锁，则自动接管并继续启动，彻底消除并发拉起多个主宿主与托盘图标闪现。
   - 拿到锁后仍探测一次已有后端（兼容 `--server-only` 等外部已启动服务），若存活则请求 `POST <base_url>/api/window/new`（携带 `{"prefer_restore_hidden": not args.autostart}`）后释放锁并退出。
2. 后端窗口调度器判定规则：
   - 若 `prefer_restore_hidden == true` 且主窗口当前处于隐藏态（`primary_state["visible"] == false`），通过主窗口 `stdin` 发送 `RESTORE\n` 直接唤醒主窗口；
   - 否则按 `34px × ((seq % 6) + 1)` 级联偏移坐标拉起新的 `--secondary` 副窗口，并登记至 `secondary_procs` 集合。
3. 副窗口在初始化 WebView2 时若共享 `_userDataDir` 失败，自动回退至独立进程目录 `<userDataDir>_win/p_<PID>`。
4. 后端主动请求退出（如一键更新 `/api/update/apply`）时，优先通过主窗口 `stdin` 发送 `EXIT\n` 通知宿主优雅释放系统托盘并退出（超时 4s 无响应再兜底 `terminate()`）。主窗口退出后，`app_host.py` 在 `finally` 中向所有存活的 `secondary_procs` 发送 `terminate()`（`0.35s` 后兜底 `kill()`），保存 `window_bounds.json` 到 `app_settings.json`，清理 `runtime.json`，调用 `server.stop()` 并释放单实例互斥锁。

---

## 五、Python 总控 ↔ C# 宿主进程通信契约 (stdio)

仅在主窗口进程启用（句柄创建后一次性初始化托盘与控制线程）：
- **Python → C# (`stdin`)**：
  - `RESTORE\n`：C# 后台守护线程读取后通过 `BeginInvoke(RestoreFromTray)` 在 UI 线程唤醒并前置主窗口。
  - `EXIT\n`：C# 后台守护线程读取后通过 `BeginInvoke(ExitApplication)` 在 UI 线程立即注销系统托盘并优雅关闭主窗口。
  - **管道断开（`EOF`）**：当 `Console.IsInputRedirected` 为真且 `ReadLine()` 返回 `null` 时，判定父进程 `app_host.py` 已退出或异常终止，自动触发 `ExitApplication()` 释放托盘图标并退出，避免孤儿宿主残留。
- **C# → Python (`stdout`)**：
  - `@@VISIBLE:0@@\n`：静默启动或隐藏至托盘时上报。
  - `@@VISIBLE:1@@\n`：窗口还原显示时上报。

---

## 六、C# 宿主 ↔ 前端 WebView2 通信契约 (`PostWebMessage`)

### 1. 前端 → 宿主 (`window.chrome.webview.postMessage`)

| 消息字符串 | 宿主行为 |
| :--- | :--- |
| `drag_window` | 前端顶栏在左键按下且位移达到 `4px` 拖拽阈值后触发；宿主调用 `ReleaseCapture()` + `WM_NCLBUTTONDOWN(HTCAPTION)` 启动原生窗口拖拽（单击或原地按住不触发），结束后兜底恢复动态材质 |
| `toggle_maximize` | 切换 `FormWindowState.Maximized` / `Normal` |
| `minimize` | 设置 `FormWindowState.Minimized` |
| `close` | 触发 `this.Close()`（主窗口隐藏至托盘，副窗口直接关闭） |
| `exit_app` | 主窗口彻底退出（释放托盘图标并关闭进程） |
| `query_window_state` | 查询当前窗口是否最大化，宿主回发 `window_state:maximized` / `window_state:normal` |
| `lock_maximized:0\|1` | 运行时热切换锁定最大化状态；`1` 锁定最大化并保存当前正常窗口坐标，`0` 解锁并按 `_lastNormalBounds` 恢复可自由缩放窗口 |
| `host_backdrop:<0\|1\|2>:<bgHex>[:<dark\|light>[:<trayBg>:<trayBorder>:<trayHover>:<trayFg>:<trayDanger>]]` | 切换窗口背景通道、DWM 沉浸式明暗模式与系统托盘菜单色板（兼容旧版 3 段格式与 4 段仅切明暗格式；主窗口托盘菜单含「新建窗口」项；窗口启用 `WS_EX_NOREDIRECTIONBITMAP` 并移除 `WS_POPUP \| WS_CAPTION \| WS_SYSMENU`，全模式 `MARGINS=0`；Windows 10（`build < 22000`）创建 WebView2 环境时自动追加 `--ui-disable-partial-swap` 禁用局部脏矩形交换，规避 `dwmcore.dll` 局部模糊裁切横带闪烁）：`0` = 不透明实色，`1` = 透明（无模糊，`ACCENT_DISABLED` + WebView2 `Color.Transparent`），`2` = 动态材质（静止及单击/按住未移动时保持 `SetWindowCompositionAttribute(ACCENT_ENABLE_ACRYLICBLURBEHIND, ACCENT_TRANSPARENT_ACTIVATION)`，仅在实际发生位移/缩放 `WM_MOVING` / `WM_SIZING` 期间轻量切换为 `ACCENT_ENABLE_BLURBEHIND`（`AccentFlags=0`），`WM_EXITSIZEMOVE` 即刻恢复）；扩展段依次由前端 `engine.ts` 预合成实色传入：`bgHex`（`--bg-window-solid`）、`dark\|light`（控制 `DWMWA_USE_IMMERSIVE_DARK_MODE`）、`trayBg`（`--bg-menu`）、`trayBorder`（`--border-menu`）、`trayHover`（`--bg-hover`）、`trayFg`（`--text-primary`）、`trayDanger`（`--status-danger`），主窗口即时刷新 `DynamicTrayColorTable` 与托盘菜单渲染器，副窗口安全跳过托盘刷新 |

### 2. 宿主 → 前端 (`CoreWebView2.PostWebMessageAsString`)

| 消息字符串 | 触发来源 | 前端行为 |
| :--- | :--- | :--- |
| `nav_back` | `WM_XBUTTONDOWN` (`XBUTTON1`) / `WM_APPCOMMAND` | 执行内存历史栈后退 |
| `nav_forward` | `WM_XBUTTONDOWN` (`XBUTTON2`) / `WM_APPCOMMAND` | 执行内存历史栈前进 |
| `window_state:maximized` / `normal` | 窗口尺寸变更 / `query_window_state` / 唤醒显示 | 同步前端 `ui/src/components/topbar/WindowControls.vue` 最大化/还原按钮图标状态 |
| `window_hidden` | `OnFormClosing`（主窗口隐藏至托盘或任意窗口关闭退出前）及窗口最小化时 | 前端立即暂停正在播放或加载中的视频（`DetailVideoPlayer.vue`）与伴随音频（`useDetailAudioSlideshow.ts`） |
| `window_visible` | 窗口从托盘或最小化恢复显示时 | 供前端恢复动态壁纸等后台暂停项 |

---

## 七、窗口几何持久化与自动隐藏任务栏热区

- **`data/window_bounds.json`**（主窗口隐藏/退出时写入）：
  ```json
  { "x": 120, "y": 80, "width": 1520, "height": 960, "maximized": false }
  ```
- **自动隐藏任务栏兼容（最大化与铺满窗口态）**：`CreateParams` 移除 `WS_POPUP`（保持无边框 `WS_OVERLAPPED | WS_THICKFRAME`）避免被 Explorer 误判为全屏独占应用；`WM_GETMINMAXINFO` 与 `WM_WINDOWPOSCHANGING` 优先通过 `SHAppBarMessage(ABM_GETAUTOHIDEBAREX)`（回退 `ABM_GETSTATE` / `ABM_GETTASKBARPOS`）检测当前显示器自动隐藏任务栏边缘，并在**窗口外框层**为任务栏所在屏幕边缘（底/顶/左/右）让出 `2px` 唤醒热区；`WM_NCCALCSIZE` 直接返回 `0` 将完整外框作为客户区。
- **副窗口前端隔离**：前端通过 `?secondary=1` 识别副窗口身份；副窗口启动默认进入 `gallery` 视图，且 `schedulePersistUiState()` 直接跳过落盘，避免覆盖主窗口保存的栏目与画师状态。
