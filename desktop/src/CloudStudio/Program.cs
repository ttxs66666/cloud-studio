using System;
using System.Windows.Forms;
using Velopack;

namespace OrcaWorkbench
{
    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            // Child mode: hosts the local-tools service inside this process's job.
            if ((args.Length == 4 || (args.Length == 5 && args[4] == "orca,t3")) && args[0] == "--local-backend-host")
                return LocalBackend.RunOwnedHost(args[1], args[2], args[3], args.Length == 5 ? args[4] : null);

            // Install / update / uninstall hooks. Returns immediately on a normal start.
            try { VelopackApp.Build().Run(); } catch { }

            // Same taskbar identity as the installed shortcuts, whoever started the process.
            Native.SetAppUserModelId(AppInstance.AppUserModelId());
            NetworkPolicy.Configure();
            if (args.Length == 2 && args[0] == "--self-test") return SelfTest.Run(args[1]);

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            bool hidden = Array.IndexOf(args, "--tray") >= 0
                || Environment.GetEnvironmentVariable("CLOUD_STUDIO_START_HIDDEN") == "1"
                || Environment.GetEnvironmentVariable("ORCA_WORKBENCH_START_HIDDEN") == "1";
            try
            {
                StateStore store = new StateStore();
                AppState initialState = store.Load();
                LauncherConfig config = LauncherConfig.Load(initialState.settings?.serverUrl);
                UpdateConfig updateConfig = UpdateConfig.Load();
                using (AppInstance instance = new AppInstance(AppInstance.Scope(config)))
                {
                    if (!instance.IsPrimary) return 0; // the running window was asked to show itself
                    using (MainForm form = new MainForm(config, updateConfig, hidden))
                    {
                        instance.Watch(form.RestorePanel, form);
                        Application.Run(form);
                    }
                }
                return 0;
            }
            catch
            {
                MessageBox.Show("云端工作室未能启动。请重新安装或检查配置文件。", "云端工作室", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 1;
            }
        }
    }
}
