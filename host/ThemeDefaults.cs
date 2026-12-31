// @role: 宿主出厂默认主题色常量（构建期由 tools/gen_host_theme_defaults.py 自动生成，禁止手工修改）.
// AUTO-GENERATED from ui/src/theme/presets/dark.json + ui/src/theme/tokenRegistry.ts
// Source preset: dark

using System.Drawing;

namespace PhanesDB
{
    internal static class ThemeDefaults
    {
        public const bool IsDarkMode = true;

        // 出厂默认窗口底色与系统托盘菜单色板（与前端 resolveComputedTokens 预合成实色严格一致）.
        public static readonly Color WindowBg = Color.FromArgb(9, 9, 11); // #09090b
        public static readonly Color TrayBg = Color.FromArgb(14, 14, 17); // #0e0e11
        public static readonly Color TrayBorder = Color.FromArgb(33, 33, 36); // #212124
        public static readonly Color TrayHover = Color.FromArgb(26, 26, 29); // #1a1a1d
        public static readonly Color TrayFg = Color.FromArgb(255, 255, 255); // #ffffff
        public static readonly Color TrayDanger = Color.FromArgb(239, 68, 68); // #ef4444

        // 深/浅模式派生基准锚点（来源于 tokenRegistry.ts，供冷启动直读 data/config/theme.json 派生使用）.
        public static readonly Color DarkCanvas = Color.FromArgb(0, 0, 0); // #000000
        public static readonly Color DarkInk = Color.FromArgb(255, 255, 255); // #ffffff
        public static readonly Color DarkDanger = Color.FromArgb(239, 68, 68); // #ef4444
        public static readonly Color LightCanvas = Color.FromArgb(255, 255, 255); // #ffffff
        public static readonly Color LightInk = Color.FromArgb(17, 24, 39); // #111827
        public static readonly Color LightDanger = Color.FromArgb(220, 38, 38); // #dc2626
    }
}
