// PhanesDB 原生 Windows 一键启动器 (host/PhanesDBLauncher.cs)
// - 编译为根目录 PhanesDB.exe（嵌入 host/phanesdb.ico 应用图标），采用 C# 5 兼容语法
// - 常规启动（已就绪）：零黑框直接以 .venv\Scripts\pythonw.exe 拉起 app_host.py 并立刻退出（不占用文件锁）
// - 首次运行或环境缺失（全新克隆 / 依赖变更）：优先以 pythonw.exe / pyw.exe 无黑框拉起 tools/bootstrap.py
//   图形进度窗口（tools/update_window.py）完成初始化与构建；缺失图形组件或 pythonw.exe 时自动回退进度控制台 (--cli)

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Windows.Forms;

namespace PhanesDBLauncher
{
    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
            string venvPythonw = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            string venvPython = Path.Combine(root, ".venv", "Scripts", "python.exe");
            string appHostPy = Path.Combine(root, "app_host.py");
            string bootstrapPy = Path.Combine(root, "tools", "bootstrap.py");

            if (!File.Exists(appHostPy))
            {
                MessageBox.Show(
                    "未找到主程序入口 app_host.py，请确认 PhanesDB.exe 位于项目根目录。",
                    "PhanesDB 启动失败",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }

            bool isAutoStart = HasArg(args, "--autostart");
            if (IsEnvironmentReady(root, venvPythonw, venvPython, isAutoStart))
            {
                return LaunchProcess(
                    venvPythonw,
                    BuildArgString(new string[] { appHostPy }, args),
                    root,
                    true
                );
            }

            if (!File.Exists(bootstrapPy))
            {
                MessageBox.Show(
                    "缺少环境初始化脚本 tools\\bootstrap.py，请重新拉取完整仓库。",
                    "PhanesDB 启动失败",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }

            string pyExe;
            string pyPrefixArgs;
            if (!FindSystemPython(venvPython, out pyExe, out pyPrefixArgs))
            {
                MessageBox.Show(
                    "未检测到 Python 3 环境，无法初始化 PhanesDB 虚拟环境。\n\n" +
                    "请先从 https://www.python.org/downloads/ 安装 Python 3.11 或更高版本\n" +
                    "（安装时勾选 \"Add Python to PATH\"），然后重新双击 PhanesDB.exe。",
                    "PhanesDB 缺少 Python 环境",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning
                );
                return 1;
            }

            string launchExe = pyExe;
            string launchPrefix = pyPrefixArgs;
            bool useGui = false;
            string updateWindowPy = Path.Combine(root, "tools", "update_window.py");
            string guiExe;
            string guiPrefix;
            if (File.Exists(updateWindowPy) && TryResolveWindowlessPython(pyExe, pyPrefixArgs, out guiExe, out guiPrefix))
            {
                launchExe = guiExe;
                launchPrefix = guiPrefix;
                useGui = true;
            }

            var baseArgs = new List<string>();
            if (!string.IsNullOrEmpty(launchPrefix))
            {
                baseArgs.Add(launchPrefix);
            }
            baseArgs.Add(bootstrapPy);
            baseArgs.Add("--root");
            baseArgs.Add(root);
            baseArgs.Add("--launch-after");
            if (!isAutoStart)
            {
                baseArgs.Add("--pause-on-error");
            }
            if (!useGui)
            {
                baseArgs.Add("--cli");
            }

            return LaunchProcess(
                launchExe,
                BuildArgString(baseArgs.ToArray(), args),
                root,
                useGui
            );
        }

        private static bool HasArg(string[] args, string flag)
        {
            if (args == null) return false;
            for (int i = 0; i < args.Length; i++)
            {
                if (string.Equals(args[i], flag, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
            return false;
        }

        private static bool IsEnvironmentReady(string root, string venvPythonw, string venvPython, bool skipRequirementsHash)
        {
            if (!File.Exists(venvPythonw) || !File.Exists(venvPython))
            {
                return false;
            }
            string uiIndex = Path.Combine(root, "ui", "dist", "index.html");
            if (!File.Exists(uiIndex))
            {
                return false;
            }
            string hostExe = Path.Combine(root, "host", "PhanesDBHost.exe");
            if (!File.Exists(hostExe))
            {
                return false;
            }
            if (skipRequirementsHash)
            {
                return true;
            }
            string reqPath = Path.Combine(root, "requirements.txt");
            if (File.Exists(reqPath))
            {
                string stampPath = Path.Combine(root, "data", ".bootstrap_state.json");
                if (!File.Exists(stampPath))
                {
                    return false;
                }
                try
                {
                    string expectedHash = ComputeFileSha256(reqPath);
                    string stampText = File.ReadAllText(stampPath, Encoding.UTF8);
                    if (stampText.IndexOf(expectedHash, StringComparison.OrdinalIgnoreCase) < 0)
                    {
                        return false;
                    }
                }
                catch
                {
                    return false;
                }
            }
            return true;
        }

        private static string ComputeFileSha256(string filePath)
        {
            using (var sha = SHA256.Create())
            using (var fs = File.OpenRead(filePath))
            {
                byte[] hash = sha.ComputeHash(fs);
                var sb = new StringBuilder(hash.Length * 2);
                for (int i = 0; i < hash.Length; i++)
                {
                    sb.Append(hash[i].ToString("x2"));
                }
                return sb.ToString();
            }
        }

        private static bool FindSystemPython(string venvPython, out string exePath, out string prefixArg)
        {
            exePath = null;
            prefixArg = null;

            if (File.Exists(venvPython))
            {
                exePath = venvPython;
                return true;
            }

            string pyLauncher = FindOnPath("py.exe");
            if (pyLauncher == null && File.Exists(@"C:\Windows\py.exe"))
            {
                pyLauncher = @"C:\Windows\py.exe";
            }
            if (pyLauncher != null)
            {
                exePath = pyLauncher;
                prefixArg = "-3";
                return true;
            }

            string onPath = FindOnPath("python.exe");
            if (onPath != null && !IsWindowsStoreStub(onPath))
            {
                exePath = onPath;
                return true;
            }

            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            var searchRoots = new string[]
            {
                Path.Combine(localAppData, "Programs", "Python"),
                @"C:\Program Files",
                @"C:\"
            };
            var found = new List<string>();
            for (int i = 0; i < searchRoots.Length; i++)
            {
                string dir = searchRoots[i];
                if (!Directory.Exists(dir)) continue;
                try
                {
                    string[] subs = Directory.GetDirectories(dir, "Python3*");
                    for (int j = 0; j < subs.Length; j++)
                    {
                        string cand = Path.Combine(subs[j], "python.exe");
                        if (File.Exists(cand))
                        {
                            found.Add(cand);
                        }
                    }
                }
                catch
                {
                }
            }
            if (found.Count > 0)
            {
                found.Sort(StringComparer.OrdinalIgnoreCase);
                exePath = found[found.Count - 1];
                return true;
            }

            return false;
        }

        private static bool TryResolveWindowlessPython(string pyExe, string pyPrefixArg, out string guiExe, out string guiPrefixArg)
        {
            guiExe = null;
            guiPrefixArg = pyPrefixArg;
            if (string.IsNullOrEmpty(pyExe))
            {
                return false;
            }
            string fileName = Path.GetFileName(pyExe);
            if (string.Equals(fileName, "pythonw.exe", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(fileName, "pyw.exe", StringComparison.OrdinalIgnoreCase))
            {
                guiExe = pyExe;
                return true;
            }
            if (string.Equals(fileName, "python.exe", StringComparison.OrdinalIgnoreCase))
            {
                string dir = Path.GetDirectoryName(pyExe);
                if (!string.IsNullOrEmpty(dir))
                {
                    string cand = Path.Combine(dir, "pythonw.exe");
                    if (File.Exists(cand))
                    {
                        guiExe = cand;
                        return true;
                    }
                }
                return false;
            }
            if (string.Equals(fileName, "py.exe", StringComparison.OrdinalIgnoreCase))
            {
                string dir = Path.GetDirectoryName(pyExe);
                if (!string.IsNullOrEmpty(dir))
                {
                    string sibling = Path.Combine(dir, "pyw.exe");
                    if (File.Exists(sibling))
                    {
                        guiExe = sibling;
                        return true;
                    }
                }
                string onPath = FindOnPath("pyw.exe");
                if (onPath != null)
                {
                    guiExe = onPath;
                    return true;
                }
                return false;
            }
            return false;
        }

        private static bool IsWindowsStoreStub(string path)
        {
            return path.IndexOf(@"\WindowsApps\", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        private static string FindOnPath(string fileName)
        {
            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? string.Empty;
            string[] dirs = pathEnv.Split(new char[] { ';' }, StringSplitOptions.RemoveEmptyEntries);
            for (int i = 0; i < dirs.Length; i++)
            {
                string d = dirs[i].Trim().Trim('"');
                if (string.IsNullOrEmpty(d)) continue;
                try
                {
                    string full = Path.Combine(d, fileName);
                    if (File.Exists(full))
                    {
                        return full;
                    }
                }
                catch
                {
                }
            }
            return null;
        }

        private static int LaunchProcess(string fileName, string arguments, string workingDir, bool windowless)
        {
            try
            {
                var psi = new ProcessStartInfo();
                psi.FileName = fileName;
                psi.Arguments = arguments;
                psi.WorkingDirectory = workingDir;
                if (windowless)
                {
                    psi.UseShellExecute = false;
                    psi.CreateNoWindow = true;
                }
                else
                {
                    psi.UseShellExecute = true;
                    psi.WindowStyle = ProcessWindowStyle.Normal;
                }
                Process.Start(psi);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "无法启动进程：" + fileName + "\n\n" + ex.Message,
                    "PhanesDB 启动失败",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
        }

        private static string BuildArgString(string[] first, string[] extra)
        {
            var sb = new StringBuilder();
            AppendArgs(sb, first);
            AppendArgs(sb, extra);
            return sb.ToString();
        }

        private static void AppendArgs(StringBuilder sb, string[] items)
        {
            if (items == null) return;
            for (int i = 0; i < items.Length; i++)
            {
                if (sb.Length > 0) sb.Append(' ');
                sb.Append(QuoteArg(items[i]));
            }
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new char[] { ' ', '\t', '"' }) < 0) return arg;
            return "\"" + arg.Replace("\"", "\\\"") + "\"";
        }
    }
}
