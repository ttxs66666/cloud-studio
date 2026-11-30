using System;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;

namespace OrcaWorkbench
{
    // One window per Windows user, server and build. A second launch brings the
    // running window forward instead.
    internal sealed class AppInstance : IDisposable
    {
        private Mutex mutex;
        private EventWaitHandle activation;
        private RegisteredWaitHandle registration;
        private bool ownsMutex;
        public bool IsPrimary { get { return ownsMutex; } }

        private static string Identity(LauncherConfig config)
        {
            return WindowsIdentity.GetCurrent().User.Value + "\n" + config.baseUrl + "\n" + config.buildId;
        }

        // Test hook: ORCA_WORKBENCH_INSTANCE=<name> runs a separate instance (with its own
        // ORCA_WORKBENCH_DATA) next to the installed app. Empty for the real app.
        private static string TestInstance()
        {
            string name = Environment.GetEnvironmentVariable("CLOUD_STUDIO_INSTANCE")
                ?? Environment.GetEnvironmentVariable("ORCA_WORKBENCH_INSTANCE");
            return !String.IsNullOrEmpty(name) && System.Text.RegularExpressions.Regex.IsMatch(name, @"\A[a-z0-9]{1,16}\z") ? name : "";
        }

        public static string Scope(LauncherConfig config)
        {
            string suffix = TestInstance();
            using (SHA256 sha = SHA256.Create())
                return "Local\\CloudStudio-" + BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(Identity(config)))).Replace("-", "").Substring(0, 40) + (suffix.Length > 0 ? "-" + suffix : "");
        }

        // Velopack package id (desktop\build\build.ps1 --packId).
        public const string PackId = "CloudStudio";

        // Taskbar identity. Equals the System.AppUserModel.ID Velopack writes on the desktop
        // and Start-menu shortcuts ("velopack." + packId), so every way of starting the app
        // (shortcut, restart after an update, autostart, a second launch) shares one taskbar
        // button and one pinned icon. Test instances get their own.
        public static string AppUserModelId()
        {
            string suffix = TestInstance();
            return "velopack." + PackId + (suffix.Length > 0 ? ".test-" + suffix : "");
        }

        // Name used by the original single-file launcher (OrcaCloudLauncher.cs).
        public static string LegacyScope(LauncherConfig config)
        {
            using (SHA256 sha = SHA256.Create())
                return "Local\\OrcaLauncher-" + BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(Identity(config)))).Replace("-", "");
        }

        public static bool LegacyRunning(LauncherConfig config)
        {
            if (!config.Ready) return false;
            Mutex existing;
            try
            {
                if (!Mutex.TryOpenExisting(LegacyScope(config) + "-owner", out existing)) return false;
                existing.Dispose();
                return true;
            }
            catch (UnauthorizedAccessException) { return true; }
            catch { return false; }
        }

        // Asks the old launcher to show its window so the user can choose
        // "退出并断开" there. Nothing is closed from here.
        public static bool ShowLegacyWindow(LauncherConfig config)
        {
            EventWaitHandle handle;
            try
            {
                if (!EventWaitHandle.TryOpenExisting(LegacyScope(config) + "-activate", out handle)) return false;
                using (handle) handle.Set();
                return true;
            }
            catch { return false; }
        }

        public AppInstance(string scope)
        {
            activation = new EventWaitHandle(false, EventResetMode.AutoReset, scope + "-activate");
            mutex = new Mutex(false, scope + "-owner");
            try { ownsMutex = mutex.WaitOne(0); } catch (AbandonedMutexException) { ownsMutex = true; }
            if (!ownsMutex) activation.Set();
        }

        public void Watch(Action restore, System.Windows.Forms.Control owner)
        {
            IntPtr handle = owner.Handle; // force a handle before a worker can post
            registration = ThreadPool.RegisterWaitForSingleObject(activation, delegate
            {
                try { if (!owner.IsDisposed) owner.BeginInvoke(restore); }
                catch (InvalidOperationException) { }
            }, null, Timeout.Infinite, false);
        }

        public void Dispose()
        {
            if (registration != null) { registration.Unregister(null); registration = null; }
            if (activation != null) { activation.Dispose(); activation = null; }
            if (mutex != null) { if (ownsMutex) mutex.ReleaseMutex(); mutex.Dispose(); mutex = null; ownsMutex = false; }
        }
    }
}
