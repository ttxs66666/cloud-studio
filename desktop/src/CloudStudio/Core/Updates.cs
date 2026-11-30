using System;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;
using Velopack;
using Velopack.Sources;

namespace OrcaWorkbench
{
    // Online updates from the private GitHub repository's releases (Velopack).
    internal sealed class UpdateService
    {
        private readonly UpdateManager manager;
        private readonly SemaphoreSlim gate = new SemaphoreSlim(1, 1);
        private UpdateInfo pending;
        private bool downloaded;

        public string State { get; private set; }        // disabled | idle | checking | none | available | downloading | ready | error
        public string Message { get; private set; }
        public string AvailableVersion { get; private set; }
        public string Notes { get; private set; }
        public int Progress { get; private set; }
        public long LastCheckedMs { get; private set; }
        public bool Enabled { get; private set; }

        public UpdateService(UpdateConfig config)
        {
            State = "disabled";
            try
            {
                // Test hook: a local release folder instead of GitHub (see README, "测试更新").
                string localFeed = Environment.GetEnvironmentVariable("CLOUD_STUDIO_UPDATE_DIR")
                    ?? Environment.GetEnvironmentVariable("ORCA_WORKBENCH_UPDATE_DIR");
                if (!String.IsNullOrWhiteSpace(localFeed) && System.IO.Path.IsPathRooted(localFeed) && System.IO.Directory.Exists(localFeed))
                    manager = new UpdateManager(localFeed);
                else if (!config.Ready) { Message = "此版本未配置在线更新通道。"; return; }
                else manager = new UpdateManager(new GithubSource(config.repoUrl, String.IsNullOrEmpty(config.token) ? null : config.token, false));
                if (!manager.IsInstalled) { Message = "当前是未安装的开发版本，不检查在线更新。"; return; }
                Enabled = true; State = "idle"; Message = "";
            }
            catch { Message = "在线更新组件初始化失败。"; }
        }

        public string CurrentVersion
        {
            get
            {
                try { if (manager != null && manager.IsInstalled && manager.CurrentVersion != null) return manager.CurrentVersion.ToString(); }
                catch { }
                Version version = Assembly.GetExecutingAssembly().GetName().Version;
                return version.Major + "." + version.Minor + "." + version.Build;
            }
        }

        public object Snapshot()
        {
            return new { enabled = Enabled, state = State, message = Message ?? "", current = CurrentVersion,
                available = AvailableVersion ?? "", notes = Notes ?? "", progress = Progress, lastChecked = LastCheckedMs };
        }

        public async Task CheckAsync(Action changed)
        {
            if (!Enabled || State == "downloading" || State == "ready") return;
            if (!await gate.WaitAsync(0)) return;
            try
            {
                State = "checking"; Message = ""; changed();
                UpdateInfo info = await Task.Run(() => manager.CheckForUpdatesAsync());
                LastCheckedMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                if (info == null || info.TargetFullRelease == null)
                {
                    pending = null; AvailableVersion = null; Notes = null;
                    State = "none"; Message = "已是最新版本。";
                }
                else
                {
                    pending = info;
                    AvailableVersion = info.TargetFullRelease.Version.ToString();
                    Notes = Trim(info.TargetFullRelease.NotesMarkdown, 4000);
                    State = "available"; Message = "发现新版本 " + AvailableVersion + "。";
                }
            }
            catch (Exception failure)
            {
                State = "error"; Message = Describe(failure);
            }
            finally { gate.Release(); changed(); }
        }

        public async Task DownloadAsync(Action changed)
        {
            if (!Enabled || pending == null || State == "downloading") return;
            if (!await gate.WaitAsync(0)) return;
            try
            {
                State = "downloading"; Progress = 0; Message = "正在下载新版本…"; changed();
                int last = -1;
                await Task.Run(() => manager.DownloadUpdatesAsync(pending, percent =>
                {
                    Progress = Math.Max(0, Math.Min(100, percent));
                    if (Progress != last) { last = Progress; changed(); }
                }, CancellationToken.None));
                downloaded = true; State = "ready"; Progress = 100; Message = "新版本已下载，重启后完成更新。";
            }
            catch (Exception failure)
            {
                State = "error"; Message = Describe(failure);
            }
            finally { gate.Release(); changed(); }
        }

        public bool ReadyToApply { get { return Enabled && downloaded && pending != null; } }

        // Hands the swap to Velopack's updater, which waits for this process to
        // exit, replaces the app and starts the new version.
        public void ApplyAfterExit()
        {
            if (!ReadyToApply) return;
            manager.WaitExitThenApplyUpdates(pending.TargetFullRelease, false, true, new string[0]);
        }

        private static string Describe(Exception failure)
        {
            string text = failure.ToString();
            if (text.IndexOf("401", StringComparison.Ordinal) >= 0 || text.IndexOf("403", StringComparison.Ordinal) >= 0 || text.IndexOf("Unauthorized", StringComparison.OrdinalIgnoreCase) >= 0)
                return "更新通道的访问凭证已失效，请联系提供者获取新版本。";
            if (text.IndexOf("404", StringComparison.Ordinal) >= 0)
                return "更新通道里还没有可用的发布版本。";
            if (failure is System.Net.Http.HttpRequestException || failure is System.Net.WebException || failure is TaskCanceledException)
                return "无法连接更新服务器，请检查网络后重试。";
            return "检查更新未完成，请稍后重试。";
        }

        private static string Trim(string text, int limit)
        {
            if (String.IsNullOrEmpty(text)) return "";
            return text.Length > limit ? text.Substring(0, limit) + "…" : text;
        }
    }
}
