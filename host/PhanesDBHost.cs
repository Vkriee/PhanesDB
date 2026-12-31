// Windows 10 原生无边框 DWM/WebView2 宿主窗口 (PhanesDBHost.cs)
// - 复用系统内置 Microsoft Edge WebView2 Runtime (158+)，零额外浏览器体积
// - 原生 Per-Monitor V2 高分屏 DPI 感知
// - DWM 深色沉浸式边框 + Windows 11 原生圆角阴影 (DWMWCP_ROUND) + 纯 DWM 透明背景通道（不叠加系统不透明底色）
// - 窗口三键（最小化 / 最大化 / 关闭）由前端 TopBar.vue 渲染以实现主题/毛玻璃零接缝，宿主保留边缘缩放热区与窗口状态同步
// - 退出时自动持久化窗口坐标、尺寸与最大化状态

using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;

namespace PhanesDB
{
    internal static class NativeWin32
    {
        public const int WM_SIZE = 0x0005;
        public const int WM_NCLBUTTONDOWN = 0x00A1;
        public const int WM_SYSCOMMAND = 0x0112;
        public const int WM_GETMINMAXINFO = 0x0024;
        public const int WM_WINDOWPOSCHANGING = 0x0046;
        public const int WM_NCCALCSIZE = 0x0083;
        public const int WM_NCHITTEST = 0x0084;
        public const int WM_NCXBUTTONDOWN = 0x00AB;
        public const int WM_XBUTTONDOWN = 0x020B;
        public const int WM_SIZING = 0x0214;
        public const int WM_MOVING = 0x0216;
        public const int WM_EXITSIZEMOVE = 0x0232;
        public const int WM_DPICHANGED = 0x02E0;
        public const int WM_APPCOMMAND = 0x0319;

        public const int SIZE_RESTORED = 0;
        public const int SIZE_MINIMIZED = 1;
        public const int SIZE_MAXIMIZED = 2;

        public const int SC_SIZE = 0xF000;
        public const int SC_MOVE = 0xF010;
        public const int SC_RESTORE = 0xF120;

        public const int XBUTTON1 = 0x0001;
        public const int XBUTTON2 = 0x0002;
        public const int APPCOMMAND_BROWSER_BACKWARD = 1;
        public const int APPCOMMAND_BROWSER_FORWARD = 2;

        public const int HTCLIENT = 1;
        public const int HTCAPTION = 2;
        public const int HTLEFT = 10;
        public const int HTRIGHT = 11;
        public const int HTTOP = 12;
        public const int HTTOPLEFT = 13;
        public const int HTTOPRIGHT = 14;
        public const int HTBOTTOM = 15;
        public const int HTBOTTOMLEFT = 16;
        public const int HTBOTTOMRIGHT = 17;

        public const int GW_CHILD = 5;

        public const int WM_SETICON = 0x0080;
        public const int ICON_SMALL = 0;
        public const int ICON_BIG = 1;

        public const int SM_CXSIZEFRAME = 32;
        public const int SM_CYSIZEFRAME = 33;
        public const int SM_CXPADDEDBORDER = 92;

        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_SYSTEMBACKDROP_TYPE = 38;
        public const int DWMSBT_NONE = 1;

        public const int WCA_ACCENT_POLICY = 19;
        public const int ACCENT_DISABLED = 0;
        public const int ACCENT_ENABLE_BLURBEHIND = 3;
        public const int ACCENT_ENABLE_ACRYLICBLURBEHIND = 4;
        // Win32 透明模糊激活标志（Alpha=1 仅启用 DWM 亚克力模糊，不叠加系统颜色，着色全由前端 CSS 控制）
        public const uint ACCENT_TRANSPARENT_ACTIVATION = 1u << 24;

        public const int WS_POPUP = unchecked((int)0x80000000);
        public const int WS_CAPTION = 0x00C00000;
        public const int WS_SYSMENU = 0x00080000;
        public const int WS_THICKFRAME = 0x00040000;
        public const int WS_MINIMIZEBOX = 0x00020000;
        public const int WS_MAXIMIZEBOX = 0x00010000;
        public const int WS_CLIPCHILDREN = 0x02000000;
        public const int WS_EX_NOREDIRECTIONBITMAP = 0x00200000;

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT
        {
            public int X, Y;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MINMAXINFO
        {
            public POINT ptReserved;
            public POINT ptMaxSize;
            public POINT ptMaxPosition;
            public POINT ptMinTrackSize;
            public POINT ptMaxTrackSize;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT
        {
            public int Left, Top, Right, Bottom;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct WINDOWPOS
        {
            public IntPtr hwnd;
            public IntPtr hwndInsertAfter;
            public int x;
            public int y;
            public int cx;
            public int cy;
            public uint flags;
        }

        public const uint SWP_NOSIZE = 0x0001;
        public const uint SWP_NOMOVE = 0x0002;

        [StructLayout(LayoutKind.Sequential)]
        public struct MARGINS
        {
            public int cxLeftWidth, cxRightWidth, cyTopHeight, cyBottomHeight;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct AccentPolicy
        {
            public int AccentState;
            public int AccentFlags;
            public uint GradientColor;
            public int AnimationId;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct WindowCompositionAttributeData
        {
            public int Attribute;
            public IntPtr Data;
            public int SizeOfData;
        }

        [DllImport("user32.dll")]
        public static extern int SetWindowCompositionAttribute(IntPtr hwnd, ref WindowCompositionAttributeData data);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll")]
        public static extern uint GetDpiForWindow(IntPtr hwnd);

        [DllImport("user32.dll")]
        public static extern int GetSystemMetricsForDpi(int nIndex, uint dpi);

        [DllImport("user32.dll")]
        public static extern bool IsZoomed(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ReleaseCapture();

        [DllImport("user32.dll")]
        public static extern IntPtr SendMessage(IntPtr hWnd, int Msg, IntPtr wParam, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);

        [DllImport("user32.dll")]
        public static extern int SetWindowRgn(IntPtr hWnd, IntPtr hRgn, bool bRedraw);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateRectRgn(int x1, int y1, int x2, int y2);

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("dwmapi.dll")]
        public static extern int DwmExtendFrameIntoClientArea(IntPtr hWnd, ref MARGINS pMarInset);

        public const uint ABM_GETSTATE = 0x00000004;
        public const uint ABM_GETTASKBARPOS = 0x00000005;
        public const uint ABM_GETAUTOHIDEBAREX = 0x0000000B;
        public const int ABS_AUTOHIDE = 0x0000001;
        public const uint ABE_LEFT = 0;
        public const uint ABE_TOP = 1;
        public const uint ABE_RIGHT = 2;
        public const uint ABE_BOTTOM = 3;
        public const uint MONITOR_DEFAULTTONEAREST = 2;
        public const uint MONITORINFOF_PRIMARY = 1;

        [StructLayout(LayoutKind.Sequential)]
        public struct APPBARDATA
        {
            public uint cbSize;
            public IntPtr hWnd;
            public uint uCallbackMessage;
            public uint uEdge;
            public RECT rc;
            public IntPtr lParam;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MONITORINFO
        {
            public uint cbSize;
            public RECT rcMonitor;
            public RECT rcWork;
            public uint dwFlags;
        }

        [DllImport("shell32.dll")]
        public static extern UIntPtr SHAppBarMessage(uint dwMessage, ref APPBARDATA pData);

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct RTL_OSVERSIONINFOW
        {
            public uint dwOSVersionInfoSize;
            public uint dwMajorVersion;
            public uint dwMinorVersion;
            public uint dwBuildNumber;
            public uint dwPlatformId;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
            public string szCSDVersion;
        }

        [DllImport("ntdll.dll", ExactSpelling = true)]
        public static extern int RtlGetVersion(ref RTL_OSVERSIONINFOW lpVersionInformation);

        public static bool IsWindows10OrOlder()
        {
            try
            {
                var info = new RTL_OSVERSIONINFOW();
                info.dwOSVersionInfoSize = (uint)Marshal.SizeOf(typeof(RTL_OSVERSIONINFOW));
                if (RtlGetVersion(ref info) == 0)
                {
                    // Windows 11 首个正式版为 Build 22000
                    return info.dwMajorVersion < 10 || (info.dwMajorVersion == 10 && info.dwBuildNumber < 22000);
                }
            }
            catch { }
            return false;
        }

        [DllImport("user32.dll")]
        public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);

        [DllImport("user32.dll")]
        public static extern IntPtr MonitorFromRect(ref RECT lprc, uint dwFlags);

        [DllImport("user32.dll")]
        public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern uint RegisterWindowMessage(string lpString);
    }

    public sealed class HostForm : Form
    {
        private readonly string _targetUrl;
        private readonly string _userDataDir;
        private readonly string _boundsOutPath;
        private readonly bool _isSecondary;
        private readonly bool _startSilent;
        private readonly bool _initMaximizedFromBounds;
        private bool _initMaximized;
        private bool _lockMaximized = false;
        private bool _wasMinimized = false;
        private bool _hasShownOnce = false;
        private bool _webViewStarted = false;
        private bool _appliedDeferredMax = false;
        private CoreWebView2Environment _env;
        private CoreWebView2Controller _controller;

        private Rectangle _lastNormalBounds;
        private readonly object _trayLock = new object();
        private readonly uint _taskbarCreatedMsg;
        private Icon _windowIconBig;
        private Icon _windowIconSmall;
        private NotifyIcon _trayIcon;
        private ContextMenuStrip _trayMenu;
        private DynamicTrayColorTable _trayColorTable;
        private ToolStripMenuItem _trayShowItem;
        private ToolStripMenuItem _trayNewWinItem;
        private ToolStripMenuItem _trayExitItem;
        private bool _primaryHostInitialized = false;
        private bool _exitHooksBound = false;
        private bool _allowRealExit = false;
        private bool? _lastNotifiedMax = null;

        // 0 = 不透明实色，1 = 纯透明（无模糊），2 = 亚克力模糊（毛玻璃）
        private int _backdropMode = 0;
        private bool _isMovingOrSizing = false;
        private bool _isDarkMode = ThemeDefaults.IsDarkMode;
        private Color _bgColor = ThemeDefaults.WindowBg;
        private Color _trayBg = ThemeDefaults.TrayBg;
        private Color _trayBorder = ThemeDefaults.TrayBorder;
        private Color _trayHover = ThemeDefaults.TrayHover;
        private Color _trayFg = ThemeDefaults.TrayFg;
        private Color _trayDanger = ThemeDefaults.TrayDanger;

        public HostForm(
            string targetUrl,
            string userDataDir,
            string boundsOutPath,
            string iconPath,
            int? initX,
            int? initY,
            int initW,
            int initH,
            bool initMax,
            bool isSecondary = false,
            bool startSilent = false,
            string themeConfigPath = "",
            bool lockMaximized = false)
        {
            _targetUrl = targetUrl;
            _userDataDir = userDataDir;
            _boundsOutPath = boundsOutPath;
            _isSecondary = isSecondary;
            _startSilent = startSilent && !_isSecondary;
            _lockMaximized = lockMaximized;
            _initMaximizedFromBounds = initMax;
            _initMaximized = initMax || lockMaximized;
            _taskbarCreatedMsg = NativeWin32.RegisterWindowMessage("TaskbarCreated");
            if (_isSecondary)
            {
                _allowRealExit = true;
            }

            LoadInitialHostTheme(themeConfigPath);

            this.Text = "PhanesDB";
            this.BackColor = _bgColor;
            // 关闭 OptimizedDoubleBuffer，避免 WinForms 后台不透明位图覆写 Alpha=255 导致 DWM 透明失效
            this.SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint | ControlStyles.ResizeRedraw, true);

            // 无原生标题栏/系统按钮（彻底消除右上角双组图标与 DWM 黑色非客户区底板），在 CreateParams 中保留 WS_THICKFRAME 缩放能力
            this.FormBorderStyle = FormBorderStyle.None;
            this.ControlBox = false;
            this.MinimumSize = new Size(980, 640);

            LoadWindowIcons(iconPath);

            Rectangle reqBounds = new Rectangle(initX ?? 120, initY ?? 80, Math.Max(980, initW), Math.Max(640, initH));
            if (initX.HasValue && initY.HasValue && IsVisibleOnAnyScreen(reqBounds))
            {
                this.StartPosition = FormStartPosition.Manual;
                this.Bounds = reqBounds;
            }
            else
            {
                this.StartPosition = FormStartPosition.CenterScreen;
                this.Size = new Size(Math.Max(980, initW), Math.Max(640, initH));
            }
            _lastNormalBounds = this.Bounds;

            // 静默启动保持 ShowInTaskbar 默认为 true，仅由 SetVisibleCore(false) 保持窗体不可见；
            // 严禁在 CreateHandle 后切换 ShowInTaskbar，否则 WinForms 会调用 RecreateHandle() 销毁旧 HWND 并释放已挂载的 WebView2 控制器
            if (!_startSilent && _initMaximized)
            {
                _appliedDeferredMax = true;
                this.WindowState = FormWindowState.Maximized;
            }
        }

        private sealed class DynamicTrayColorTable : ProfessionalColorTable
        {
            private Color _bg;
            private Color _border;
            private Color _hover;

            public DynamicTrayColorTable(Color bg, Color border, Color hover)
            {
                _bg = bg;
                _border = border;
                _hover = hover;
            }

            public void Update(Color bg, Color border, Color hover)
            {
                _bg = bg;
                _border = border;
                _hover = hover;
            }

            public override Color MenuBorder { get { return _border; } }
            public override Color MenuItemBorder { get { return _border; } }
            public override Color MenuItemSelected { get { return _hover; } }
            public override Color ToolStripDropDownBackground { get { return _bg; } }
            public override Color ImageMarginGradientBegin { get { return _bg; } }
            public override Color ImageMarginGradientMiddle { get { return _bg; } }
            public override Color ImageMarginGradientEnd { get { return _bg; } }
            public override Color SeparatorDark { get { return _border; } }
            public override Color SeparatorLight { get { return _border; } }
        }

        private static int ClampByte(double value)
        {
            int n = (int)Math.Floor(value + 0.5);
            if (n < 0) return 0;
            if (n > 255) return 255;
            return n;
        }

        private static Color MixRgb(Color c1, double w1, Color c2)
        {
            double w2 = 1.0 - w1;
            int r = ClampByte(c1.R * w1 + c2.R * w2);
            int g = ClampByte(c1.G * w1 + c2.G * w2);
            int b = ClampByte(c1.B * w1 + c2.B * w2);
            return Color.FromArgb(255, r, g, b);
        }

        private static bool TryExtractJsonString(string json, string key, out string val)
        {
            val = null;
            if (string.IsNullOrEmpty(json)) return false;
            var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*\"([^\"]*)\"");
            if (!m.Success) return false;
            val = m.Groups[1].Value;
            return true;
        }

        private static bool TryExtractJsonInt(string json, string key, out int val)
        {
            val = 0;
            if (string.IsNullOrEmpty(json)) return false;
            var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*(-?\\d+)");
            if (!m.Success) return false;
            return int.TryParse(m.Groups[1].Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out val);
        }

        private static bool TryExtractJsonObject(string json, string key, out string block)
        {
            block = null;
            if (string.IsNullOrEmpty(json)) return false;
            var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*\\{");
            if (!m.Success) return false;
            int start = m.Index + m.Length - 1;
            int depth = 0;
            bool inStr = false;
            for (int i = start; i < json.Length; i++)
            {
                char ch = json[i];
                if (inStr)
                {
                    if (ch == '\\' && i + 1 < json.Length) { i++; continue; }
                    if (ch == '"') inStr = false;
                }
                else
                {
                    if (ch == '"') inStr = true;
                    else if (ch == '{') depth++;
                    else if (ch == '}')
                    {
                        depth--;
                        if (depth == 0)
                        {
                            block = json.Substring(start, i - start + 1);
                            return true;
                        }
                    }
                }
            }
            return false;
        }

        private void LoadInitialHostTheme(string themeConfigPath)
        {
            _isDarkMode = ThemeDefaults.IsDarkMode;
            _bgColor = ThemeDefaults.WindowBg;
            _trayBg = ThemeDefaults.TrayBg;
            _trayBorder = ThemeDefaults.TrayBorder;
            _trayHover = ThemeDefaults.TrayHover;
            _trayFg = ThemeDefaults.TrayFg;
            _trayDanger = ThemeDefaults.TrayDanger;

            string resolvedPath = themeConfigPath;
            if (string.IsNullOrEmpty(resolvedPath) && !string.IsNullOrEmpty(_userDataDir))
            {
                try
                {
                    string parent = Path.GetDirectoryName(_userDataDir.TrimEnd('\\', '/'));
                    if (!string.IsNullOrEmpty(parent))
                    {
                        resolvedPath = Path.Combine(Path.Combine(parent, "config"), "theme.json");
                    }
                }
                catch { }
            }
            if (string.IsNullOrEmpty(resolvedPath)) return;

            string[] candidates = new string[] { resolvedPath, resolvedPath + ".bak" };
            for (int i = 0; i < candidates.Length; i++)
            {
                string path = candidates[i];
                if (!File.Exists(path)) continue;
                try
                {
                    string raw = File.ReadAllText(path, Encoding.UTF8);
                    int ver;
                    if (TryExtractJsonInt(raw, "version", out ver) && (ver < 1 || ver > 1))
                    {
                        continue;
                    }
                    string seedBlock;
                    if (!TryExtractJsonObject(raw, "seed", out seedBlock))
                    {
                        continue;
                    }
                    string modeStr;
                    bool isDark = ThemeDefaults.IsDarkMode;
                    if (TryExtractJsonString(seedBlock, "mode", out modeStr))
                    {
                        if (string.Equals(modeStr, "light", StringComparison.OrdinalIgnoreCase)) isDark = false;
                        else if (string.Equals(modeStr, "dark", StringComparison.OrdinalIgnoreCase)) isDark = true;
                    }

                    string neutralStr;
                    Color neutralSeed = ThemeDefaults.WindowBg;
                    bool hasNeutral = TryExtractJsonString(seedBlock, "neutral", out neutralStr) && TryParseHexColor(neutralStr, out neutralSeed);

                    Color canvas = isDark ? ThemeDefaults.DarkCanvas : ThemeDefaults.LightCanvas;
                    Color ink = isDark ? ThemeDefaults.DarkInk : ThemeDefaults.LightInk;
                    Color danger = isDark ? ThemeDefaults.DarkDanger : ThemeDefaults.LightDanger;

                    Color windowBg = hasNeutral ? MixRgb(neutralSeed, 0.86, canvas) : ThemeDefaults.WindowBg;
                    Color elevated = hasNeutral ? MixRgb(neutralSeed, 0.86, ink) : ThemeDefaults.TrayBg;
                    Color trayBg = hasNeutral ? MixRgb(elevated, 0.97, windowBg) : ThemeDefaults.TrayBg;
                    Color trayBorder = hasNeutral ? MixRgb(ink, 0.14, trayBg) : ThemeDefaults.TrayBorder;
                    Color trayHover = hasNeutral ? MixRgb(ink, 0.08, trayBg) : ThemeDefaults.TrayHover;
                    Color trayFg = hasNeutral ? (isDark ? ThemeDefaults.DarkInk : MixRgb(ink, 0.95, neutralSeed)) : ThemeDefaults.TrayFg;
                    Color trayDanger = danger;

                    string overridesBlock;
                    if (TryExtractJsonObject(raw, "overrides", out overridesBlock))
                    {
                        string ov;
                        if (TryExtractJsonString(overridesBlock, "--bg-window-solid", out ov)) windowBg = ParseHexColor(ov, windowBg);
                        if (TryExtractJsonString(overridesBlock, "--bg-menu", out ov)) trayBg = ParseHexColor(ov, trayBg);
                        if (TryExtractJsonString(overridesBlock, "--border-menu", out ov)) trayBorder = ParseHexColor(ov, trayBorder);
                        if (TryExtractJsonString(overridesBlock, "--bg-hover", out ov)) trayHover = ParseHexColor(ov, trayHover);
                        if (TryExtractJsonString(overridesBlock, "--text-primary", out ov)) trayFg = ParseHexColor(ov, trayFg);
                        if (TryExtractJsonString(overridesBlock, "--status-danger", out ov)) trayDanger = ParseHexColor(ov, trayDanger);
                    }

                    _isDarkMode = isDark;
                    _bgColor = windowBg;
                    _trayBg = trayBg;
                    _trayBorder = trayBorder;
                    _trayHover = trayHover;
                    _trayFg = trayFg;
                    _trayDanger = trayDanger;
                    return;
                }
                catch { }
            }
        }

        private void LoadWindowIcons(string iconPath)
        {
            Size bigSize = SystemInformation.IconSize;
            Size smallSize = SystemInformation.SmallIconSize;

            if (!string.IsNullOrEmpty(iconPath) && File.Exists(iconPath))
            {
                try { _windowIconBig = new Icon(iconPath, bigSize); } catch { }
                try { _windowIconSmall = new Icon(iconPath, smallSize); } catch { }
                if (_windowIconBig == null)
                {
                    try { _windowIconBig = new Icon(iconPath); } catch { }
                }
            }

            if (_windowIconBig == null)
            {
                try
                {
                    Icon embedded = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                    if (embedded != null)
                    {
                        _windowIconBig = embedded;
                    }
                }
                catch { }
            }

            if (_windowIconSmall == null && _windowIconBig != null)
            {
                try { _windowIconSmall = new Icon(_windowIconBig, smallSize); } catch { }
            }

            Icon primaryIcon = _windowIconBig ?? _windowIconSmall;
            if (primaryIcon != null)
            {
                try { this.Icon = primaryIcon; } catch { }
            }
        }

        private void ApplyWindowIcons()
        {
            if (!this.IsHandleCreated || this.IsDisposed) return;
            try
            {
                Icon bigIcon = _windowIconBig ?? this.Icon;
                Icon smallIcon = _windowIconSmall ?? bigIcon;
                if (bigIcon != null)
                {
                    NativeWin32.SendMessage(this.Handle, NativeWin32.WM_SETICON, (IntPtr)NativeWin32.ICON_BIG, bigIcon.Handle);
                }
                if (smallIcon != null)
                {
                    NativeWin32.SendMessage(this.Handle, NativeWin32.WM_SETICON, (IntPtr)NativeWin32.ICON_SMALL, smallIcon.Handle);
                }
            }
            catch { }
        }

        private void DisposeWindowIcons()
        {
            Icon small = _windowIconSmall;
            Icon big = _windowIconBig;
            _windowIconSmall = null;
            _windowIconBig = null;
            if (small != null && !object.ReferenceEquals(small, big))
            {
                try { small.Dispose(); } catch { }
            }
            if (big != null)
            {
                try { big.Dispose(); } catch { }
            }
        }

        private void InitSystemTray()
        {
            _trayMenu = new ContextMenuStrip();
            _trayColorTable = new DynamicTrayColorTable(_trayBg, _trayBorder, _trayHover);
            _trayMenu.Renderer = new ToolStripProfessionalRenderer(_trayColorTable);
            _trayMenu.ShowImageMargin = false;

            _trayShowItem = new ToolStripMenuItem("显示 PhanesDB");
            _trayShowItem.Click += (s, e) => RestoreFromTray();

            _trayNewWinItem = new ToolStripMenuItem("新建窗口");
            _trayNewWinItem.Click += (s, e) => Task.Run(() => RequestNewWindow());

            _trayExitItem = new ToolStripMenuItem("彻底退出");
            _trayExitItem.Click += (s, e) => ExitApplication();

            _trayMenu.Items.Add(_trayShowItem);
            _trayMenu.Items.Add(_trayNewWinItem);
            _trayMenu.Items.Add(new ToolStripSeparator());
            _trayMenu.Items.Add(_trayExitItem);

            ApplyTrayTheme();

            _trayIcon = new NotifyIcon
            {
                Icon = _windowIconSmall ?? _windowIconBig ?? this.Icon ?? SystemIcons.Application,
                Text = "PhanesDB",
                ContextMenuStrip = _trayMenu,
                Visible = true,
            };
            _trayIcon.MouseClick += (s, e) =>
            {
                if (e.Button == MouseButtons.Left) RestoreFromTray();
            };
            _trayIcon.DoubleClick += (s, e) => RestoreFromTray();

            if (!_exitHooksBound)
            {
                _exitHooksBound = true;
                Application.ApplicationExit += OnProcessOrAppExit;
                AppDomain.CurrentDomain.ProcessExit += OnProcessOrAppExit;
                SystemEvents.SessionEnding += OnSessionEnding;
            }
        }

        private void OnProcessOrAppExit(object sender, EventArgs e)
        {
            DisposeTrayIcon();
        }

        private void OnSessionEnding(object sender, SessionEndingEventArgs e)
        {
            _allowRealExit = true;
            DisposeTrayIcon();
        }

        private void DisposeTrayIcon()
        {
            NotifyIcon icon;
            ContextMenuStrip menu;
            lock (_trayLock)
            {
                icon = _trayIcon;
                _trayIcon = null;
                menu = _trayMenu;
                _trayMenu = null;
            }
            if (icon != null)
            {
                try { icon.Visible = false; } catch { }
                try { icon.Icon = null; } catch { }
                try { icon.Dispose(); } catch { }
            }
            if (menu != null)
            {
                try { menu.Dispose(); } catch { }
            }
        }

        private void RefreshTrayIconAfterTaskbarRestart()
        {
            ApplyWindowIcons();
            if (_isSecondary || _allowRealExit || this.IsDisposed) return;
            NotifyIcon icon;
            lock (_trayLock)
            {
                icon = _trayIcon;
            }
            if (icon == null) return;
            try
            {
                icon.Visible = false;
                icon.Visible = true;
            }
            catch { }
        }

        private void RequestUiExit()
        {
            try
            {
                if (this.IsHandleCreated && !this.IsDisposed)
                {
                    this.BeginInvoke(new Action(ExitApplication));
                    return;
                }
            }
            catch { }
            DisposeTrayIcon();
            try { Application.Exit(); } catch { }
        }

        private static void ReportVisibility(bool visible)
        {
            try
            {
                Console.Out.WriteLine(visible ? "@@VISIBLE:1@@" : "@@VISIBLE:0@@");
                Console.Out.Flush();
            }
            catch { }
        }

        private void StartStdinControlThread()
        {
            var th = new Thread(() =>
            {
                try
                {
                    while (true)
                    {
                        string line = Console.In.ReadLine();
                        if (line == null)
                        {
                            // 当 stdin 由父进程管道重定向时，EOF 说明父进程已退出/异常终止，立即自清理托盘并退出防止孤儿图标残留
                            if (Console.IsInputRedirected && !_allowRealExit)
                            {
                                RequestUiExit();
                            }
                            break;
                        }
                        string cmd = line.Trim();
                        if (cmd.Equals("RESTORE", StringComparison.OrdinalIgnoreCase))
                        {
                            if (this.IsHandleCreated && !this.IsDisposed)
                            {
                                this.BeginInvoke(new Action(RestoreFromTray));
                            }
                        }
                        else if (cmd.Equals("EXIT", StringComparison.OrdinalIgnoreCase))
                        {
                            RequestUiExit();
                            break;
                        }
                    }
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        protected override void SetVisibleCore(bool value)
        {
            if (_startSilent && !_hasShownOnce)
            {
                if (!this.IsHandleCreated)
                {
                    this.CreateHandle();
                }
                ReportVisibility(false);
                if (!_webViewStarted)
                {
                    _webViewStarted = true;
                    var _ = InitializeWebViewAsync();
                }
                base.SetVisibleCore(false);
                return;
            }
            base.SetVisibleCore(value);
        }

        private void RestoreFromTray()
        {
            if (this.IsDisposed) return;
            _hasShownOnce = true;
            if (!this.Visible)
            {
                this.Show();
            }
            if (_lockMaximized)
            {
                _appliedDeferredMax = true;
                _wasMinimized = false;
                if (this.WindowState != FormWindowState.Maximized)
                {
                    this.WindowState = FormWindowState.Maximized;
                }
            }
            else if (_initMaximized && !_appliedDeferredMax)
            {
                _appliedDeferredMax = true;
                this.WindowState = FormWindowState.Maximized;
            }
            else if (this.WindowState == FormWindowState.Minimized)
            {
                this.WindowState = FormWindowState.Normal;
            }
            this.Activate();
            this.BringToFront();
            ApplyWindowIcons();
            ApplyDwmDarkFluentFrame();
            UpdateWebViewBoundsAndRegion();
            NotifyWindowStateToWeb(true);
            PostNavMessageToWeb("window_visible");
            ReportVisibility(true);
        }

        private void RequestNewWindow()
        {
            try
            {
                var apiUri = new Uri(new Uri(_targetUrl), "/api/window/new");
                var req = (HttpWebRequest)WebRequest.Create(apiUri);
                req.Method = "POST";
                req.ContentType = "application/json";
                req.Proxy = null;
                req.Timeout = 3000;
                byte[] body = Encoding.UTF8.GetBytes("{}");
                req.ContentLength = body.Length;
                using (var rs = req.GetRequestStream())
                {
                    rs.Write(body, 0, body.Length);
                }
                using (var resp = (HttpWebResponse)req.GetResponse())
                {
                }
            }
            catch { }
        }

        private void ExitApplication()
        {
            if (_allowRealExit && this.IsDisposed) return;
            _allowRealExit = true;
            DisposeTrayIcon();
            if (!this.IsDisposed)
            {
                this.Close();
            }
        }

        private static bool IsVisibleOnAnyScreen(Rectangle rect)
        {
            foreach (var scr in Screen.AllScreens)
            {
                Rectangle inter = Rectangle.Intersect(scr.WorkingArea, rect);
                if (inter.Width >= 160 && inter.Height >= 100) return true;
            }
            return false;
        }

        private double DpiScale
        {
            get
            {
                if (!this.IsHandleCreated) return 1.0;
                uint dpi = NativeWin32.GetDpiForWindow(this.Handle);
                return dpi > 0 ? (dpi / 96.0) : 1.0;
            }
        }

        private int ResizeBorderPx
        {
            get { return (_lockMaximized || this.WindowState == FormWindowState.Maximized) ? 0 : Math.Max(4, (int)Math.Round(5 * DpiScale)); }
        }

        protected override CreateParams CreateParams
        {
            get
            {
                // 移除 WS_POPUP / WS_CAPTION / WS_SYSMENU / WS_CLIPCHILDREN：
                // 1) 杜绝系统原生右上角三键（双图标）；
                // 2) 避免最大化时 Windows 对带 WS_CAPTION 窗口施加 8px 边框外扩导致顶部被裁切；
                // 3) 避免 WS_POPUP 无边框窗体被 Windows Explorer 误判为全屏独占应用而压制自动隐藏任务栏；
                // 4) 启用 WS_EX_NOREDIRECTIONBITMAP 移除 GDI 重定向底板，让 WebView2 DirectComposition 直接参与 DWM 逐像素透明合成
                CreateParams cp = base.CreateParams;
                cp.Style &= ~(NativeWin32.WS_POPUP | NativeWin32.WS_CAPTION | NativeWin32.WS_SYSMENU | NativeWin32.WS_CLIPCHILDREN);
                cp.Style |= NativeWin32.WS_THICKFRAME | NativeWin32.WS_MINIMIZEBOX | NativeWin32.WS_MAXIMIZEBOX;
                cp.ExStyle |= NativeWin32.WS_EX_NOREDIRECTIONBITMAP;
                return cp;
            }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            ApplyWindowIcons();
            ApplyDwmDarkFluentFrame();
            if (!_isSecondary && !_primaryHostInitialized)
            {
                _primaryHostInitialized = true;
                InitSystemTray();
                StartStdinControlThread();
            }
        }

        private void ApplyTrayTheme()
        {
            if (_trayMenu == null || _trayMenu.IsDisposed) return;
            if (_trayColorTable == null)
            {
                _trayColorTable = new DynamicTrayColorTable(_trayBg, _trayBorder, _trayHover);
            }
            else
            {
                _trayColorTable.Update(_trayBg, _trayBorder, _trayHover);
            }
            _trayMenu.Renderer = new ToolStripProfessionalRenderer(_trayColorTable);
            _trayMenu.BackColor = _trayBg;
            _trayMenu.ForeColor = _trayFg;
            if (_trayShowItem != null) _trayShowItem.ForeColor = _trayFg;
            if (_trayNewWinItem != null) _trayNewWinItem.ForeColor = _trayFg;
            if (_trayExitItem != null) _trayExitItem.ForeColor = _trayDanger;
            _trayMenu.Invalidate(true);
        }

        private static bool TryParseHexColor(string hex, out Color color)
        {
            color = ThemeDefaults.WindowBg;
            if (string.IsNullOrEmpty(hex)) return false;
            string s = hex.Trim();
            if (s.StartsWith("#")) s = s.Substring(1);
            if (s.Length != 6) return false;
            int r, g, b;
            if (int.TryParse(s.Substring(0, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out r) &&
                int.TryParse(s.Substring(2, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out g) &&
                int.TryParse(s.Substring(4, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out b))
            {
                color = Color.FromArgb(255, r, g, b);
                return true;
            }
            return false;
        }

        private static Color ParseHexColor(string hex, Color fallback)
        {
            Color parsed;
            return TryParseHexColor(hex, out parsed) ? parsed : fallback;
        }

        private void ApplyAccentPolicy(int accentState, uint gradientColor)
        {
            var accent = new NativeWin32.AccentPolicy
            {
                AccentState = accentState,
                // AccentFlags = 2 仅用于 ACCENT_ENABLE_ACRYLICBLURBEHIND 以启用 GradientColor 通道；
                // 对 ACCENT_ENABLE_BLURBEHIND 必须保持 0，否则在 Win10 + WS_EX_NOREDIRECTIONBITMAP 下会退化为纯透明
                AccentFlags = (accentState == NativeWin32.ACCENT_ENABLE_ACRYLICBLURBEHIND) ? 2 : 0,
                GradientColor = gradientColor,
                AnimationId = 0
            };
            int size = Marshal.SizeOf(accent);
            IntPtr ptr = Marshal.AllocHGlobal(size);
            try
            {
                Marshal.StructureToPtr(accent, ptr, false);
                var data = new NativeWin32.WindowCompositionAttributeData
                {
                    Attribute = NativeWin32.WCA_ACCENT_POLICY,
                    SizeOfData = size,
                    Data = ptr
                };
                NativeWin32.SetWindowCompositionAttribute(this.Handle, ref data);
            }
            finally
            {
                Marshal.FreeHGlobal(ptr);
            }
        }

        private void ApplyBackdropAccentOnly()
        {
            if (!this.IsHandleCreated) return;
            try
            {
                if (_backdropMode == 1)
                {
                    // 模式 1：纯透明（无模糊）— WS_EX_NOREDIRECTIONBITMAP + ACCENT_DISABLED 直接透视桌面
                    ApplyAccentPolicy(NativeWin32.ACCENT_DISABLED, 0);
                }
                else if (_backdropMode == 2)
                {
                    // 模式 2：动态材质（亚克力模糊）— 兼容 Windows 10 & Windows 11：
                    // 静止及单击/按住未移动时保持真亚克力 ACCENT_ENABLE_ACRYLICBLURBEHIND；
                    // 仅在实际移动/缩放（WM_MOVING / WM_SIZING）期间平滑降级为 ACCENT_ENABLE_BLURBEHIND（AccentFlags = 0），
                    // 兼顾拖动流畅度与保持模糊材质不退化为纯透明
                    if (_isMovingOrSizing)
                    {
                        ApplyAccentPolicy(NativeWin32.ACCENT_ENABLE_BLURBEHIND, 0);
                    }
                    else
                    {
                        ApplyAccentPolicy(NativeWin32.ACCENT_ENABLE_ACRYLICBLURBEHIND, NativeWin32.ACCENT_TRANSPARENT_ACTIVATION);
                    }
                }
                else
                {
                    // 模式 0：不透明实色背景（由 WebView2 底色与前端 CSS 实色背景覆盖）
                    ApplyAccentPolicy(NativeWin32.ACCENT_DISABLED, 0);
                }
            }
            catch { }
        }

        private void ApplyDwmDarkFluentFrame()
        {
            if (!this.IsHandleCreated) return;
            try
            {
                int dark = _isDarkMode ? 1 : 0;
                NativeWin32.DwmSetWindowAttribute(this.Handle, NativeWin32.DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int));
                int round = 2; // DWMWCP_ROUND
                NativeWin32.DwmSetWindowAttribute(this.Handle, NativeWin32.DWMWA_WINDOW_CORNER_PREFERENCE, ref round, sizeof(int));
                int backdrop = NativeWin32.DWMSBT_NONE;
                NativeWin32.DwmSetWindowAttribute(this.Handle, NativeWin32.DWMWA_SYSTEMBACKDROP_TYPE, ref backdrop, sizeof(int));

                // 始终保持 MARGINS=0，避免 Windows 10 下 DwmExtendFrameIntoClientArea(-1) 绘制不透明黑底帧
                var zeroMargins = new NativeWin32.MARGINS { cxLeftWidth = 0, cxRightWidth = 0, cyTopHeight = 0, cyBottomHeight = 0 };
                NativeWin32.DwmExtendFrameIntoClientArea(this.Handle, ref zeroMargins);

                ApplyBackdropAccentOnly();

                if (_backdropMode == 1 || _backdropMode == 2)
                {
                    if (_controller != null)
                    {
                        _controller.DefaultBackgroundColor = Color.Transparent;
                    }
                }
                else
                {
                    this.BackColor = _bgColor;
                    if (_controller != null)
                    {
                        _controller.DefaultBackgroundColor = _bgColor;
                    }
                }
            }
            catch { }
        }

        protected override async void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            if (!_webViewStarted)
            {
                _webViewStarted = true;
                await InitializeWebViewAsync();
            }
        }

        private async Task InitializeWebViewAsync()
        {
            try
            {
                Directory.CreateDirectory(_userDataDir);
                // 启动前即启用 WebView2 透明合成通道；不透明模式由父窗口底色兜底，避免运行时切换失效
                Environment.SetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR", "0");
                // 强制绕过 Clash Verge 等系统代理直连本机 127.0.0.1，彻底消除启动代理超时全黑卡顿；
                // Windows 10 下追加 --ui-disable-partial-swap 禁用 Viz 局部脏矩形交换，避免 dwmcore.dll 在局部脏矩形边界截断 ACCENT_ENABLE_ACRYLICBLURBEHIND 垂直高斯模糊产生横带闪烁；
                // 顶栏拖拽统一走前端 postMessage("drag_window")，不再启用冗余的 msWebView2EnableDraggableRegions
                string browserArgs = "--no-proxy-server";
                if (NativeWin32.IsWindows10OrOlder())
                {
                    browserArgs += " --ui-disable-partial-swap";
                }
                var opts = new CoreWebView2EnvironmentOptions(browserArgs);
                bool needSecondaryFallback = false;
                try
                {
                    _env = await CoreWebView2Environment.CreateAsync(null, _userDataDir, opts);
                }
                catch
                {
                    if (!_isSecondary) throw;
                    needSecondaryFallback = true;
                }
                if (needSecondaryFallback)
                {
                    string fallbackDir = Path.Combine(
                        _userDataDir + "_win",
                        "p_" + System.Diagnostics.Process.GetCurrentProcess().Id.ToString());
                    Directory.CreateDirectory(fallbackDir);
                    _env = await CoreWebView2Environment.CreateAsync(null, fallbackDir, opts);
                }
                if (this.IsDisposed || !this.IsHandleCreated) return;
                var controller = await _env.CreateCoreWebView2ControllerAsync(this.Handle);
                if (this.IsDisposed || !this.IsHandleCreated)
                {
                    try { controller.Close(); } catch { }
                    return;
                }
                _controller = controller;
                _controller.DefaultBackgroundColor = Color.Transparent;

                var settings = _controller.CoreWebView2.Settings;
                settings.AreDefaultContextMenusEnabled = false;
                settings.IsStatusBarEnabled = false;
                settings.IsZoomControlEnabled = false;
                settings.AreDevToolsEnabled = true;

                _controller.CoreWebView2.WebMessageReceived += OnWebMessageReceived;
                _controller.CoreWebView2.NewWindowRequested += (s, args) =>
                {
                    args.Handled = true;
                    if (!string.IsNullOrEmpty(args.Uri))
                    {
                        try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(args.Uri) { UseShellExecute = true }); }
                        catch { }
                    }
                };

                UpdateWebViewBoundsAndRegion();
                _controller.IsVisible = true;
                _controller.CoreWebView2.Navigate(_targetUrl);
            }
            catch (Exception ex)
            {
                MessageBox.Show("初始化 WebView2 宿主失败: " + ex.Message, "PhanesDB", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        private void OnWebMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            string msg = "";
            try { msg = e.TryGetWebMessageAsString(); } catch { return; }
            if (string.IsNullOrEmpty(msg)) return;

            if (msg == "drag_window")
            {
                if (_lockMaximized) return;
                NativeWin32.ReleaseCapture();
                try
                {
                    NativeWin32.SendMessage(this.Handle, NativeWin32.WM_NCLBUTTONDOWN, (IntPtr)NativeWin32.HTCAPTION, IntPtr.Zero);
                }
                finally
                {
                    if (_isMovingOrSizing)
                    {
                        _isMovingOrSizing = false;
                        if (_backdropMode == 2)
                        {
                            ApplyBackdropAccentOnly();
                        }
                    }
                }
            }
            else if (msg == "toggle_maximize")
            {
                if (_lockMaximized) return;
                this.WindowState = (this.WindowState == FormWindowState.Maximized)
                    ? FormWindowState.Normal
                    : FormWindowState.Maximized;
                NotifyWindowStateToWeb(true);
            }
            else if (msg == "lock_maximized:1")
            {
                SetLockMaximized(true);
            }
            else if (msg == "lock_maximized:0")
            {
                SetLockMaximized(false);
            }
            else if (msg == "minimize")
            {
                this.WindowState = FormWindowState.Minimized;
            }
            else if (msg == "close")
            {
                this.Close();
            }
            else if (msg == "exit_app")
            {
                ExitApplication();
            }
            else if (msg == "query_window_state")
            {
                NotifyWindowStateToWeb(true);
            }
            else if (msg.StartsWith("host_backdrop:", StringComparison.Ordinal))
            {
                string[] parts = msg.Split(':');
                if (parts.Length >= 3)
                {
                    int nextMode = 0;
                    if (parts[1] == "1") nextMode = 1;
                    else if (parts[1] == "2") nextMode = 2;
                    Color nextBg = ParseHexColor(parts[2], _bgColor);
                    bool nextDark = _isDarkMode;
                    if (parts.Length >= 4)
                    {
                        if (string.Equals(parts[3], "light", StringComparison.OrdinalIgnoreCase)) nextDark = false;
                        else if (string.Equals(parts[3], "dark", StringComparison.OrdinalIgnoreCase)) nextDark = true;
                    }

                    Color nextTrayBg = _trayBg;
                    Color nextTrayBorder = _trayBorder;
                    Color nextTrayHover = _trayHover;
                    Color nextTrayFg = _trayFg;
                    Color nextTrayDanger = _trayDanger;
                    if (parts.Length >= 9)
                    {
                        nextTrayBg = ParseHexColor(parts[4], _trayBg);
                        nextTrayBorder = ParseHexColor(parts[5], _trayBorder);
                        nextTrayHover = ParseHexColor(parts[6], _trayHover);
                        nextTrayFg = ParseHexColor(parts[7], _trayFg);
                        nextTrayDanger = ParseHexColor(parts[8], _trayDanger);
                    }

                    bool frameChanged = (_backdropMode != nextMode) ||
                                        (_bgColor.ToArgb() != nextBg.ToArgb()) ||
                                        (_isDarkMode != nextDark);
                    bool trayChanged = (_trayBg.ToArgb() != nextTrayBg.ToArgb()) ||
                                       (_trayBorder.ToArgb() != nextTrayBorder.ToArgb()) ||
                                       (_trayHover.ToArgb() != nextTrayHover.ToArgb()) ||
                                       (_trayFg.ToArgb() != nextTrayFg.ToArgb()) ||
                                       (_trayDanger.ToArgb() != nextTrayDanger.ToArgb());

                    _backdropMode = nextMode;
                    _bgColor = nextBg;
                    _isDarkMode = nextDark;
                    _trayBg = nextTrayBg;
                    _trayBorder = nextTrayBorder;
                    _trayHover = nextTrayHover;
                    _trayFg = nextTrayFg;
                    _trayDanger = nextTrayDanger;

                    if (frameChanged)
                    {
                        ApplyDwmDarkFluentFrame();
                        this.Invalidate();
                        this.Update();
                    }
                    if (trayChanged)
                    {
                        ApplyTrayTheme();
                    }
                }
            }
        }

        private void SetLockMaximized(bool locked)
        {
            if (locked)
            {
                if (this.WindowState == FormWindowState.Normal)
                {
                    _lastNormalBounds = this.Bounds;
                }
                _lockMaximized = true;
                if (!_appliedDeferredMax)
                {
                    _initMaximized = true;
                }
                if (this.Visible || _hasShownOnce)
                {
                    _appliedDeferredMax = true;
                    this.WindowState = FormWindowState.Maximized;
                }
                UpdateWebViewBoundsAndRegion();
                NotifyWindowStateToWeb(true);
            }
            else
            {
                Rectangle restoreBounds = _lastNormalBounds;
                _lockMaximized = false;
                if (!_appliedDeferredMax)
                {
                    _initMaximized = _initMaximizedFromBounds;
                }
                if (this.WindowState == FormWindowState.Maximized)
                {
                    this.WindowState = FormWindowState.Normal;
                    if (restoreBounds.Width >= 980 && restoreBounds.Height >= 640 && IsVisibleOnAnyScreen(restoreBounds))
                    {
                        this.Bounds = restoreBounds;
                        _lastNormalBounds = restoreBounds;
                    }
                }
                UpdateWebViewBoundsAndRegion();
                NotifyWindowStateToWeb(true);
            }
        }

        private void NotifyWindowStateToWeb(bool force)
        {
            bool isMax = (this.WindowState == FormWindowState.Maximized);
            if (!force && _lastNotifiedMax.HasValue && _lastNotifiedMax.Value == isMax) return;
            _lastNotifiedMax = isMax;
            PostNavMessageToWeb(isMax ? "window_state:maximized" : "window_state:normal");
        }

        private void UpdateWebViewBoundsAndRegion()
        {
            if (_controller == null || !this.IsHandleCreated || this.IsDisposed) return;
            int w = Math.Max(1, this.ClientSize.Width);
            int h = Math.Max(1, this.ClientSize.Height);
            try
            {
                _controller.Bounds = new Rectangle(0, 0, w, h);
            }
            catch (InvalidOperationException)
            {
                _controller = null;
                return;
            }
            catch (COMException)
            {
                return;
            }

            // 仅在非最大化时为窗口四周保留 4px 缩放热区；右上角三键改由前端 TopBar.vue 渲染以实现主题零接缝
            IntPtr childHwnd = NativeWin32.GetWindow(this.Handle, NativeWin32.GW_CHILD);
            if (childHwnd != IntPtr.Zero)
            {
                if (this.WindowState == FormWindowState.Maximized)
                {
                    NativeWin32.SetWindowRgn(childHwnd, IntPtr.Zero, true);
                }
                else
                {
                    int rb = Math.Max(3, (int)Math.Round(4 * DpiScale));
                    IntPtr baseRgn = NativeWin32.CreateRectRgn(rb, rb, Math.Max(rb + 1, w - rb), Math.Max(rb + 1, h - rb));
                    // SetWindowRgn 接管 baseRgn 所有权，不可手动 DeleteObject(baseRgn)
                    NativeWin32.SetWindowRgn(childHwnd, baseRgn, true);
                }
            }
            this.Invalidate();
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            if (this.WindowState == FormWindowState.Normal)
            {
                _lastNormalBounds = this.Bounds;
            }
            UpdateWebViewBoundsAndRegion();
            NotifyWindowStateToWeb(false);
        }

        protected override void OnLocationChanged(EventArgs e)
        {
            base.OnLocationChanged(e);
            if (this.WindowState == FormWindowState.Normal)
            {
                _lastNormalBounds = this.Bounds;
            }
        }

        protected override void OnPaintBackground(PaintEventArgs e)
        {
            // WS_EX_NOREDIRECTIONBITMAP 模式下窗口无 GDI 重定向底板，直接跳过背景擦除
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            // 所有可见像素由 WebView2 DirectComposition 渲染，避免无意义的 GDI 绘制
        }

        private int HitTestClientPoint(Point pt)
        {
            if (_lockMaximized) return NativeWin32.HTCLIENT;
            int w = this.ClientSize.Width;
            int h = this.ClientSize.Height;
            int rb = ResizeBorderPx;

            if (rb > 0)
            {
                bool left = pt.X < rb;
                bool right = pt.X >= w - rb;
                bool top = pt.Y < rb;
                bool bottom = pt.Y >= h - rb;

                if (top && left) return NativeWin32.HTTOPLEFT;
                if (top && right) return NativeWin32.HTTOPRIGHT;
                if (bottom && left) return NativeWin32.HTBOTTOMLEFT;
                if (bottom && right) return NativeWin32.HTBOTTOMRIGHT;
                if (left) return NativeWin32.HTLEFT;
                if (right) return NativeWin32.HTRIGHT;
                if (bottom) return NativeWin32.HTBOTTOM;
                if (top) return NativeWin32.HTTOP;
            }

            return NativeWin32.HTCLIENT;
        }

        private static bool TryGetAutoHideTaskbarEdge(NativeWin32.MONITORINFO mi, out uint edge)
        {
            edge = NativeWin32.ABE_BOTTOM;
            try
            {
                uint[] edges = new uint[]
                {
                    NativeWin32.ABE_BOTTOM,
                    NativeWin32.ABE_TOP,
                    NativeWin32.ABE_LEFT,
                    NativeWin32.ABE_RIGHT
                };
                uint abdSize = (uint)Marshal.SizeOf(typeof(NativeWin32.APPBARDATA));
                for (int i = 0; i < edges.Length; i++)
                {
                    var exData = new NativeWin32.APPBARDATA
                    {
                        cbSize = abdSize,
                        uEdge = edges[i],
                        rc = mi.rcMonitor
                    };
                    if (NativeWin32.SHAppBarMessage(NativeWin32.ABM_GETAUTOHIDEBAREX, ref exData) != UIntPtr.Zero)
                    {
                        edge = edges[i];
                        return true;
                    }
                }

                var stateData = new NativeWin32.APPBARDATA
                {
                    cbSize = abdSize
                };
                bool globalAutoHide = ((ulong)NativeWin32.SHAppBarMessage(NativeWin32.ABM_GETSTATE, ref stateData) & NativeWin32.ABS_AUTOHIDE) != 0;
                if (!globalAutoHide)
                {
                    return false;
                }

                bool workEqualsMonitor =
                    mi.rcWork.Left == mi.rcMonitor.Left &&
                    mi.rcWork.Top == mi.rcMonitor.Top &&
                    mi.rcWork.Right == mi.rcMonitor.Right &&
                    mi.rcWork.Bottom == mi.rcMonitor.Bottom;
                bool isPrimary = (mi.dwFlags & NativeWin32.MONITORINFOF_PRIMARY) != 0;
                if (!workEqualsMonitor && !isPrimary)
                {
                    return false;
                }

                var posData = new NativeWin32.APPBARDATA
                {
                    cbSize = abdSize
                };
                if (NativeWin32.SHAppBarMessage(NativeWin32.ABM_GETTASKBARPOS, ref posData) != UIntPtr.Zero)
                {
                    edge = posData.uEdge;
                }
                return true;
            }
            catch
            {
                return false;
            }
        }

        protected override void WndProc(ref Message m)
        {
            if (_taskbarCreatedMsg != 0 && unchecked((uint)m.Msg) == _taskbarCreatedMsg)
            {
                RefreshTrayIconAfterTaskbarRestart();
            }

            switch (m.Msg)
            {
                case NativeWin32.WM_SYSCOMMAND:
                    if (_lockMaximized)
                    {
                        int sc = unchecked((int)(long)m.WParam) & 0xFFF0;
                        if (sc == NativeWin32.SC_MOVE || sc == NativeWin32.SC_SIZE)
                        {
                            return;
                        }
                        if (sc == NativeWin32.SC_RESTORE && this.WindowState != FormWindowState.Minimized)
                        {
                            return;
                        }
                    }
                    break;

                case NativeWin32.WM_SIZE:
                    {
                        int sizeType = unchecked((int)(long)m.WParam);
                        if (sizeType == NativeWin32.SIZE_MINIMIZED)
                        {
                            if (!_wasMinimized)
                            {
                                _wasMinimized = true;
                                PostNavMessageToWeb("window_hidden");
                            }
                        }
                        else if (sizeType == NativeWin32.SIZE_MAXIMIZED || sizeType == NativeWin32.SIZE_RESTORED)
                        {
                            if (_wasMinimized)
                            {
                                _wasMinimized = false;
                                if (_lockMaximized && sizeType == NativeWin32.SIZE_RESTORED && this.IsHandleCreated && !this.IsDisposed)
                                {
                                    this.BeginInvoke(new Action(delegate()
                                    {
                                        if (!this.IsDisposed && _lockMaximized && this.WindowState == FormWindowState.Normal)
                                        {
                                            this.WindowState = FormWindowState.Maximized;
                                        }
                                    }));
                                }
                                PostNavMessageToWeb("window_visible");
                            }
                        }
                        break;
                    }

                case NativeWin32.WM_MOVING:
                case NativeWin32.WM_SIZING:
                    if (_backdropMode == 2 && !_isMovingOrSizing)
                    {
                        _isMovingOrSizing = true;
                        ApplyBackdropAccentOnly();
                    }
                    break;

                case NativeWin32.WM_EXITSIZEMOVE:
                    if (_isMovingOrSizing)
                    {
                        _isMovingOrSizing = false;
                        if (_backdropMode == 2)
                        {
                            ApplyBackdropAccentOnly();
                        }
                    }
                    break;

                case NativeWin32.WM_GETMINMAXINFO:
                    {
                        // 先执行默认处理以保留 MinimumSize，再将最大化外框约束至当前显示器工作区；
                        // 开启自动隐藏任务栏时直接从窗口外框为任务栏边缘让出 2px 唤醒热区，避免外框覆盖全屏触发系统全屏判定
                        base.WndProc(ref m);
                        IntPtr hMon = NativeWin32.MonitorFromWindow(this.Handle, NativeWin32.MONITOR_DEFAULTTONEAREST);
                        var mi = new NativeWin32.MONITORINFO
                        {
                            cbSize = (uint)Marshal.SizeOf(typeof(NativeWin32.MONITORINFO))
                        };
                        if (hMon != IntPtr.Zero && NativeWin32.GetMonitorInfo(hMon, ref mi))
                        {
                            var mmi = (NativeWin32.MINMAXINFO)Marshal.PtrToStructure(
                                m.LParam, typeof(NativeWin32.MINMAXINFO));

                            int workLeft = mi.rcWork.Left;
                            int workTop = mi.rcWork.Top;
                            int workRight = mi.rcWork.Right;
                            int workBottom = mi.rcWork.Bottom;

                            uint edge;
                            if (TryGetAutoHideTaskbarEdge(mi, out edge))
                            {
                                const int taskbarHotzonePx = 2;
                                if (edge == NativeWin32.ABE_BOTTOM)
                                {
                                    workBottom = Math.Min(workBottom, mi.rcMonitor.Bottom - taskbarHotzonePx);
                                }
                                else if (edge == NativeWin32.ABE_TOP)
                                {
                                    workTop = Math.Max(workTop, mi.rcMonitor.Top + taskbarHotzonePx);
                                }
                                else if (edge == NativeWin32.ABE_LEFT)
                                {
                                    workLeft = Math.Max(workLeft, mi.rcMonitor.Left + taskbarHotzonePx);
                                }
                                else if (edge == NativeWin32.ABE_RIGHT)
                                {
                                    workRight = Math.Min(workRight, mi.rcMonitor.Right - taskbarHotzonePx);
                                }
                            }

                            int maxX = workLeft - mi.rcMonitor.Left;
                            int maxY = workTop - mi.rcMonitor.Top;
                            int maxW = Math.Max(1, workRight - workLeft);
                            int maxH = Math.Max(1, workBottom - workTop);

                            mmi.ptMaxPosition.X = maxX;
                            mmi.ptMaxPosition.Y = maxY;
                            mmi.ptMaxSize.X = maxW;
                            mmi.ptMaxSize.Y = maxH;
                            if (mmi.ptMaxTrackSize.X < maxW) mmi.ptMaxTrackSize.X = maxW;
                            if (mmi.ptMaxTrackSize.Y < maxH) mmi.ptMaxTrackSize.Y = maxH;
                            Marshal.StructureToPtr(mmi, m.LParam, false);
                            m.Result = IntPtr.Zero;
                            return;
                        }
                        return;
                    }

                case NativeWin32.WM_WINDOWPOSCHANGING:
                    {
                        // 兜底保护最大化窗口及普通窗口拉满整屏的场景：避免外框完全覆盖 rcMonitor 触发自动隐藏任务栏压制
                        if (this.IsHandleCreated && !NativeWin32.IsIconic(this.Handle))
                        {
                            var wp = (NativeWin32.WINDOWPOS)Marshal.PtrToStructure(
                                m.LParam, typeof(NativeWin32.WINDOWPOS));
                            bool noMove = (wp.flags & NativeWin32.SWP_NOMOVE) != 0;
                            bool noSize = (wp.flags & NativeWin32.SWP_NOSIZE) != 0;
                            if (!noMove || !noSize)
                            {
                                Rectangle cur = this.Bounds;
                                int x = noMove ? cur.X : wp.x;
                                int y = noMove ? cur.Y : wp.y;
                                int cx = noSize ? cur.Width : wp.cx;
                                int cy = noSize ? cur.Height : wp.cy;

                                if (cx > 0 && cy > 0)
                                {
                                    var proposed = new NativeWin32.RECT
                                    {
                                        Left = x,
                                        Top = y,
                                        Right = x + cx,
                                        Bottom = y + cy
                                    };
                                    IntPtr hMon = NativeWin32.MonitorFromRect(ref proposed, NativeWin32.MONITOR_DEFAULTTONEAREST);
                                    var mi = new NativeWin32.MONITORINFO
                                    {
                                        cbSize = (uint)Marshal.SizeOf(typeof(NativeWin32.MONITORINFO))
                                    };
                                    uint edge;
                                    if (hMon != IntPtr.Zero &&
                                        NativeWin32.GetMonitorInfo(hMon, ref mi) &&
                                        TryGetAutoHideTaskbarEdge(mi, out edge))
                                    {
                                        bool isMax = NativeWin32.IsZoomed(this.Handle);
                                        bool coversMonitor =
                                            proposed.Left <= mi.rcMonitor.Left &&
                                            proposed.Top <= mi.rcMonitor.Top &&
                                            proposed.Right >= mi.rcMonitor.Right &&
                                            proposed.Bottom >= mi.rcMonitor.Bottom;

                                        if (isMax || coversMonitor)
                                        {
                                            const int taskbarHotzonePx = 2;
                                            int minW = Math.Max(1, this.MinimumSize.Width);
                                            int minH = Math.Max(1, this.MinimumSize.Height);
                                            bool adjusted = false;

                                            if (edge == NativeWin32.ABE_BOTTOM && proposed.Bottom > mi.rcMonitor.Bottom - taskbarHotzonePx)
                                            {
                                                cy = Math.Max(minH, (mi.rcMonitor.Bottom - taskbarHotzonePx) - y);
                                                adjusted = true;
                                            }
                                            else if (edge == NativeWin32.ABE_TOP && proposed.Top < mi.rcMonitor.Top + taskbarHotzonePx)
                                            {
                                                int newTop = mi.rcMonitor.Top + taskbarHotzonePx;
                                                int delta = newTop - y;
                                                y = newTop;
                                                cy = Math.Max(minH, cy - delta);
                                                adjusted = true;
                                            }
                                            else if (edge == NativeWin32.ABE_LEFT && proposed.Left < mi.rcMonitor.Left + taskbarHotzonePx)
                                            {
                                                int newLeft = mi.rcMonitor.Left + taskbarHotzonePx;
                                                int delta = newLeft - x;
                                                x = newLeft;
                                                cx = Math.Max(minW, cx - delta);
                                                adjusted = true;
                                            }
                                            else if (edge == NativeWin32.ABE_RIGHT && proposed.Right > mi.rcMonitor.Right - taskbarHotzonePx)
                                            {
                                                cx = Math.Max(minW, (mi.rcMonitor.Right - taskbarHotzonePx) - x);
                                                adjusted = true;
                                            }

                                            if (adjusted)
                                            {
                                                if (!noMove || x != cur.X || y != cur.Y)
                                                {
                                                    wp.x = x;
                                                    wp.y = y;
                                                    wp.flags &= ~NativeWin32.SWP_NOMOVE;
                                                }
                                                if (!noSize || cx != cur.Width || cy != cur.Height)
                                                {
                                                    wp.cx = cx;
                                                    wp.cy = cy;
                                                    wp.flags &= ~NativeWin32.SWP_NOSIZE;
                                                }
                                                Marshal.StructureToPtr(wp, m.LParam, false);
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        break;
                    }

                case NativeWin32.WM_NCCALCSIZE:
                    if (m.WParam != IntPtr.Zero)
                    {
                        // 无边框窗口将整个外框作为客户区；自动隐藏任务栏 2px 唤醒热区已由 WM_GETMINMAXINFO / WM_WINDOWPOSCHANGING 在外框层让出
                        m.Result = IntPtr.Zero;
                        return;
                    }
                    break;

                case NativeWin32.WM_NCHITTEST:
                    {
                        int xy = unchecked((int)(long)m.LParam);
                        Point screenPt = new Point((short)(xy & 0xFFFF), (short)((xy >> 16) & 0xFFFF));
                        Point clientPt = this.PointToClient(screenPt);
                        int ht = HitTestClientPoint(clientPt);
                        m.Result = (IntPtr)ht;
                        return;
                    }

                case NativeWin32.WM_XBUTTONDOWN:
                case NativeWin32.WM_NCXBUTTONDOWN:
                    {
                        int xbtn = (unchecked((int)(long)m.WParam) >> 16) & 0xFFFF;
                        if (xbtn == NativeWin32.XBUTTON1)
                        {
                            PostNavMessageToWeb("nav_back");
                            m.Result = (IntPtr)1;
                            return;
                        }
                        if (xbtn == NativeWin32.XBUTTON2)
                        {
                            PostNavMessageToWeb("nav_forward");
                            m.Result = (IntPtr)1;
                            return;
                        }
                        break;
                    }

                case NativeWin32.WM_APPCOMMAND:
                    {
                        int cmd = (unchecked((int)(long)m.LParam) >> 16) & 0x0FFF;
                        if (cmd == NativeWin32.APPCOMMAND_BROWSER_BACKWARD)
                        {
                            PostNavMessageToWeb("nav_back");
                            m.Result = (IntPtr)1;
                            return;
                        }
                        if (cmd == NativeWin32.APPCOMMAND_BROWSER_FORWARD)
                        {
                            PostNavMessageToWeb("nav_forward");
                            m.Result = (IntPtr)1;
                            return;
                        }
                        break;
                    }
            }
            base.WndProc(ref m);
        }

        private void PostNavMessageToWeb(string action)
        {
            try
            {
                if (_controller != null && _controller.CoreWebView2 != null)
                {
                    _controller.CoreWebView2.PostWebMessageAsString(action);
                }
            }
            catch { }
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!_allowRealExit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                SaveWindowBoundsSnapshot();
                PostNavMessageToWeb("window_hidden");
                this.Hide();
                ReportVisibility(false);
                return;
            }

            SaveWindowBoundsSnapshot();
            PostNavMessageToWeb("window_hidden");
            try { this.Hide(); } catch { }
            DisposeTrayIcon();

            uint browserPid = 0;
            try
            {
                if (_controller != null && _controller.CoreWebView2 != null)
                {
                    browserPid = _controller.CoreWebView2.BrowserProcessId;
                }
            }
            catch { }

            try
            {
                if (_controller != null)
                {
                    _controller.Close();
                    _controller = null;
                }
            }
            catch { }

            // 窗口已隐藏，和平等待 WebView2 浏览器进程将缓存/IndexedDB 落盘并自然退出（绝不强杀）
            if (browserPid != 0)
            {
                try
                {
                    using (var proc = Process.GetProcessById((int)browserPid))
                    {
                        if (!proc.HasExited)
                        {
                            proc.WaitForExit(8000);
                        }
                    }
                }
                catch { }
            }
            base.OnFormClosing(e);
        }

        protected override void Dispose(bool disposing)
        {
            if (_exitHooksBound)
            {
                _exitHooksBound = false;
                try { Application.ApplicationExit -= OnProcessOrAppExit; } catch { }
                try { AppDomain.CurrentDomain.ProcessExit -= OnProcessOrAppExit; } catch { }
                try { SystemEvents.SessionEnding -= OnSessionEnding; } catch { }
            }
            if (disposing)
            {
                DisposeTrayIcon();
            }
            base.Dispose(disposing);
            if (disposing)
            {
                DisposeWindowIcons();
            }
        }

        private void SaveWindowBoundsSnapshot()
        {
            if (string.IsNullOrEmpty(_boundsOutPath)) return;
            try
            {
                if (_lockMaximized)
                {
                    if (File.Exists(_boundsOutPath)) return;
                    Rectangle lb = _lastNormalBounds;
                    string lockedJson = string.Format(
                        "{{\n  \"x\": {0},\n  \"y\": {1},\n  \"width\": {2},\n  \"height\": {3},\n  \"maximized\": false\n}}\n",
                        lb.X, lb.Y, Math.Max(980, lb.Width), Math.Max(640, lb.Height)
                    );
                    Directory.CreateDirectory(Path.GetDirectoryName(_boundsOutPath));
                    string tmpLocked = _boundsOutPath + ".tmp";
                    File.WriteAllText(tmpLocked, lockedJson, new UTF8Encoding(false));
                    if (File.Exists(_boundsOutPath)) File.Delete(_boundsOutPath);
                    File.Move(tmpLocked, _boundsOutPath);
                    return;
                }
                bool isMax = (this.WindowState == FormWindowState.Maximized);
                Rectangle b = (this.WindowState == FormWindowState.Normal) ? this.Bounds : _lastNormalBounds;
                string json = string.Format(
                    "{{\n  \"x\": {0},\n  \"y\": {1},\n  \"width\": {2},\n  \"height\": {3},\n  \"maximized\": {4}\n}}\n",
                    b.X, b.Y, Math.Max(980, b.Width), Math.Max(640, b.Height), isMax ? "true" : "false"
                );
                Directory.CreateDirectory(Path.GetDirectoryName(_boundsOutPath));
                File.WriteAllText(_boundsOutPath, json, new UTF8Encoding(false));
            }
            catch { }
        }
    }

    internal static class Program
    {
        [STAThread]
        public static int Main(string[] args)
        {
            // 开启 Per-Monitor V2 DPI 感知 (-4)
            try { NativeWin32.SetProcessDpiAwarenessContext((IntPtr)(-4)); } catch { }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            string url = "http://127.0.0.1:18960/";
            string dataDir = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "webview2_data");
            string boundsOut = "";
            string iconPath = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "phanesdb.ico");
            string themeConfigPath = "";
            int? x = null, y = null;
            int w = 1520, h = 960;
            bool max = false;
            bool isSecondary = false;
            bool startSilent = false;
            bool lockMaximized = false;

            int parsedInt = 0;
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--url" && i + 1 < args.Length) url = args[++i];
                else if (a == "--data-dir" && i + 1 < args.Length) dataDir = args[++i];
                else if (a == "--bounds-out" && i + 1 < args.Length) boundsOut = args[++i];
                else if (a == "--icon" && i + 1 < args.Length) iconPath = args[++i];
                else if (a == "--theme-config" && i + 1 < args.Length) themeConfigPath = args[++i];
                else if (a == "--x" && i + 1 < args.Length && int.TryParse(args[++i], out parsedInt)) x = parsedInt;
                else if (a == "--y" && i + 1 < args.Length && int.TryParse(args[++i], out parsedInt)) y = parsedInt;
                else if (a == "--width" && i + 1 < args.Length && int.TryParse(args[++i], out parsedInt)) w = parsedInt;
                else if (a == "--height" && i + 1 < args.Length && int.TryParse(args[++i], out parsedInt)) h = parsedInt;
                else if (a == "--maximized") max = true;
                else if (a == "--secondary") isSecondary = true;
                else if (a == "--silent") startSilent = true;
                else if (a == "--lock-maximized") lockMaximized = true;
            }

            using (var form = new HostForm(url, dataDir, boundsOut, iconPath, x, y, w, h, max, isSecondary, startSilent, themeConfigPath, lockMaximized))
            {
                Application.Run(form);
            }
            return 0;
        }
    }
}
