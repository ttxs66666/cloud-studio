using System;
using System.IO;
using System.Text;
using Microsoft.Win32;

namespace OrcaWorkbench
{
    internal static class AppPaths
    {
        public static string AppDirectory { get { return AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\'); } }
        public static string UiDirectory { get { return Path.Combine(AppDirectory, "ui"); } }
        public static string ExecutablePath { get { return System.Reflection.Assembly.GetExecutingAssembly().Location; } }

        // App-owned data (window, settings, embedded browser profile). Kept apart
        // from the install folder, which the updater replaces.
        public static string DataRoot
        {
            get
            {
                string overrideRoot = Environment.GetEnvironmentVariable("CLOUD_STUDIO_DATA")
                    ?? Environment.GetEnvironmentVariable("ORCA_WORKBENCH_DATA");
                if (!String.IsNullOrWhiteSpace(overrideRoot) && Path.IsPathRooted(overrideRoot)) return Path.GetFullPath(overrideRoot).TrimEnd('\\');
                return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CloudStudioData");
            }
        }
        public static string WebViewData { get { return Path.Combine(DataRoot, "WebView2"); } }
        public static string StatePath { get { return Path.Combine(DataRoot, "state.json"); } }
        public static string NewT3WebViewProfile(string dataRoot)
        {
            // Chromium appends its IndexedDB paths here. Account hashes and nested
            // session directories can push those paths past Windows' path limit.
            // A fresh profile still isolates every initialization and account lifetime.
            return Path.Combine(dataRoot, "BrowserProfiles", "t3", Guid.NewGuid().ToString("N"));
        }
    }

    internal sealed class AppSettings
    {
        public string closeAction { get; set; }          // "tray" or "exit"
        public bool autoOpenWorkbench { get; set; }
        public bool? preloadWorkbench { get; set; }      // null = default (on)
        [System.Web.Script.Serialization.ScriptIgnore] public bool PreloadEnabled { get { return preloadWorkbench != false; } }
        public bool autoConnectLocal { get; set; }
        public bool startWithWindows { get; set; }
        public bool autoCheckUpdates { get; set; }
        public bool trayHintShown { get; set; }
        public bool sidebarCollapsed { get; set; }
        public string theme { get; set; }                 // skin: light / dark (warm) / deep (navy) / system
        public string serverUrl { get; set; }             // user-configured HTTPS origin for generic builds
        public int[] window { get; set; }                 // x, y, width, height (normal state)
        public bool maximized { get; set; }

        public static readonly string[] Themes = { "light", "dark", "deep", "system" };

        public static AppSettings Defaults()
        {
            return new AppSettings { closeAction = "tray", autoCheckUpdates = true, theme = "light", serverUrl = "" };
        }
        public void Normalize()
        {
            if (closeAction != "tray" && closeAction != "exit") closeAction = "tray";
            if (Array.IndexOf(Themes, theme) < 0) theme = "light";
            serverUrl = LauncherConfig.NormalizeOrigin(serverUrl);
            if (window != null && window.Length != 4) window = null;
        }
    }

    internal sealed class AppState
    {
        public string installationId { get; set; }
        public AppSettings settings { get; set; }
    }

    // Only non-secret values are persisted here: a random installation id for the
    // embedded workbench session and window/behaviour preferences.
    internal sealed class StateStore
    {
        private readonly string path;
        public StateStore() { path = AppPaths.StatePath; }

        public AppState Load()
        {
            try
            {
                FileInfo file = new FileInfo(path);
                if (file.Exists && file.Length <= 64 * 1024)
                {
                    AppState state = Json.Read<AppState>(File.ReadAllText(path, Encoding.UTF8));
                    Guid installation;
                    if (state != null && Guid.TryParseExact(state.installationId, "N", out installation))
                    {
                        if (state.settings == null) state.settings = AppSettings.Defaults();
                        state.settings.Normalize();
                        return state;
                    }
                }
            }
            catch { }
            return new AppState { installationId = Guid.NewGuid().ToString("N"), settings = AppSettings.Defaults() };
        }

        public void Save(AppState state)
        {
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            string pending = path + ".pending";
            File.WriteAllText(pending, Json.Write(state), new UTF8Encoding(false));
            if (File.Exists(path)) File.Replace(pending, path, null);
            else File.Move(pending, path);
        }
    }

    // Timing trace for tuning (CLOUD_STUDIO_TRACE=1). Event names and numbers only.
    internal static class Trace
    {
        private static readonly bool enabled = Environment.GetEnvironmentVariable("CLOUD_STUDIO_TRACE") == "1"
            || Environment.GetEnvironmentVariable("ORCA_WORKBENCH_TRACE") == "1";
        private static readonly object gate = new object();
        private static readonly System.Diagnostics.Stopwatch clock = System.Diagnostics.Stopwatch.StartNew();
        public static void Write(string line)
        {
            if (!enabled) return;
            try
            {
                lock (gate)
                    File.AppendAllText(Path.Combine(AppPaths.DataRoot, "trace.log"),
                        clock.ElapsedMilliseconds.ToString().PadLeft(7) + " ms  " + line + Environment.NewLine, new UTF8Encoding(false));
            }
            catch { }
        }
    }

    internal static class AutoStart
    {
        private const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string ValueName = "CloudStudio";

        public static void Apply(bool enabled)
        {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunKey))
            {
                if (key == null) return;
                if (enabled) key.SetValue(ValueName, "\"" + AppPaths.ExecutablePath + "\" --tray", RegistryValueKind.String);
                else if (key.GetValue(ValueName) != null) key.DeleteValue(ValueName, false);
            }
        }
    }
}
