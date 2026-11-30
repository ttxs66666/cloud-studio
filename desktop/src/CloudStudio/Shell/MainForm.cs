using System;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace OrcaWorkbench
{
    // The app window. The interface is a local web page (ui\) in one WebView2;
    // the cloud workbench is a second WebView2 placed over the page's content
    // area. Native code keeps every credential; the page only gets display data.
    internal sealed partial class MainForm : Form
    {
        internal const string ShellHost = "app.cloud-studio.local";

        private LauncherConfig config;
        private LauncherConfig publicConfig;
        private readonly UpdateService updates;
        private readonly StateStore store = new StateStore();
        private readonly AppState state;
        private LaunchApi api;
        private RuntimeSession runtime;
        private LocalBackend backend;
        private readonly bool startHidden;
        private readonly bool devMode;

        private CoreWebView2Environment environment;
        private readonly WebView2 shell;
        private bool shellReady, revealAllowed, holdHidden = true;
        private bool closing, allowClose, exitRequested, resourcesDisposed, applyUpdateOnExit;

        private NotifyIcon tray;
        private Icon trayIcon;
        private ContextMenuStrip trayMenu;
        private ToolStripMenuItem trayShow, trayOpen, trayDisconnect, trayExit;
        private readonly Timer runtimeTimer = new Timer { Interval = 1000 };
        private readonly Timer housekeeping = new Timer { Interval = 3000 };
        private readonly Timer revealFallback = new Timer { Interval = 4000 };
        private readonly Timer snapshotTimer = new Timer { Interval = 20000 };
        private DateTime nextUpdateCheck = DateTime.UtcNow.AddSeconds(20);

        public MainForm(LauncherConfig configuration, UpdateConfig updateConfig, bool hidden)
        {
            config = configuration;
            publicConfig = configuration;
            startHidden = hidden;
            devMode = Environment.GetEnvironmentVariable("CLOUD_STUDIO_DEVTOOLS") == "1"
                || Environment.GetEnvironmentVariable("ORCA_WORKBENCH_DEVTOOLS") == "1";
            updates = new UpdateService(updateConfig);
            state = store.Load();
            try { store.Save(state); } catch { }
            if (publicConfig.AccountLogin) InitializeAccountLogin();

            SuspendLayout();
            AutoScaleMode = AutoScaleMode.None;
            Text = "云端工作室";
            Icon = LoadIcon();
            Color canvas = ThemeCanvas(EffectiveTheme(state.settings.theme));
            BackColor = canvas;
            FormBorderStyle = FormBorderStyle.Sizable;
            StartPosition = FormStartPosition.Manual;
            ShowInTaskbar = true;
            shell = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = canvas, TabIndex = 0 };
            Controls.Add(shell);
            ResumeLayout(false);

            PlaceWindow();
            BuildTray();

            runtimeTimer.Tick += async delegate { await RuntimeTick(); };
            housekeeping.Tick += delegate { Housekeeping(); };
            revealFallback.Tick += delegate { revealFallback.Stop(); Reveal(); };
            snapshotTimer.Tick += async delegate { await CaptureSnapshotAsync(false); };
            snapshotTimer.Start();
            Resize += delegate { OnWindowResized(); };
            Move += delegate { RememberBounds(); };
            FormClosing += OnClosing;
            Activated += delegate { EmitWindow(); };
            Deactivate += async delegate { EmitWindow(); await CaptureSnapshotAsync(false); };
        }

        internal static Icon LoadIcon()
        {
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("studio.ico"))
            {
                if (stream == null) return SystemIcons.Application;
                using (Icon icon = new Icon(stream)) return (Icon)icon.Clone();
            }
        }

        // ---------- Window frame: native sizing borders, custom title bar ----------

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            ApplyTheme();
            BeginInvoke(new Action(async () => await InitializeAsync()));
        }

        protected override void SetVisibleCore(bool value)
        {
            if (holdHidden && value)
            {
                if (!IsHandleCreated) CreateHandle();
                value = false;
            }
            base.SetVisibleCore(value);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Native.WM_NCCALCSIZE)
            {
                int fx, fy;
                Native.FrameThickness(Handle, out fx, out fy);
                bool maximized = Native.IsZoomed(Handle);
                if (m.WParam != IntPtr.Zero)
                {
                    Native.NCCALCSIZE_PARAMS p = (Native.NCCALCSIZE_PARAMS)Marshal.PtrToStructure(m.LParam, typeof(Native.NCCALCSIZE_PARAMS));
                    p.rgrc0 = ClientFromWindow(p.rgrc0, fx, fy, maximized);
                    Marshal.StructureToPtr(p, m.LParam, false);
                }
                else
                {
                    Native.RECT r = (Native.RECT)Marshal.PtrToStructure(m.LParam, typeof(Native.RECT));
                    Marshal.StructureToPtr(ClientFromWindow(r, fx, fy, maximized), m.LParam, false);
                }
                m.Result = IntPtr.Zero;
                return;
            }
            if (m.Msg == Native.WM_DPICHANGED)
            {
                Native.RECT suggested = (Native.RECT)Marshal.PtrToStructure(m.LParam, typeof(Native.RECT));
                Native.SetWindowPos(Handle, IntPtr.Zero, suggested.left, suggested.top, suggested.right - suggested.left,
                    suggested.bottom - suggested.top, Native.SWP_NOZORDER | Native.SWP_NOACTIVATE);
                m.Result = IntPtr.Zero;
                return;
            }
            base.WndProc(ref m);
        }

        // Keep the invisible sizing frame on the left, right and bottom; drop the
        // caption. A maximized window overhangs the monitor, so inset all sides.
        private static Native.RECT ClientFromWindow(Native.RECT r, int fx, int fy, bool maximized)
        {
            r.left += fx; r.right -= fx; r.bottom -= fy;
            if (maximized) r.top += fy;
            return r;
        }

        internal void BeginDrag()
        {
            if (MouseButtons != MouseButtons.Left || WindowState == FormWindowState.Minimized) return;
            Native.ReleaseCapture();
            Native.SendMessage(Handle, Native.WM_NCLBUTTONDOWN, (IntPtr)Native.HTCAPTION, IntPtr.Zero);
        }

        internal void BeginResize(string edge)
        {
            if (MouseButtons != MouseButtons.Left || WindowState != FormWindowState.Normal) return;
            int hit = edge == "topleft" ? Native.HTTOPLEFT : edge == "topright" ? Native.HTTOPRIGHT : Native.HTTOP;
            Native.ReleaseCapture();
            Native.SendMessage(Handle, Native.WM_NCLBUTTONDOWN, (IntPtr)hit, IntPtr.Zero);
        }

        internal void ToggleMaximize()
        {
            WindowState = WindowState == FormWindowState.Maximized ? FormWindowState.Normal : FormWindowState.Maximized;
        }

        private static float SystemScale()
        {
            try { using (Graphics screen = Graphics.FromHwnd(IntPtr.Zero)) return Math.Max(1f, screen.DpiX / 96f); }
            catch { return 1f; }
        }

        private void PlaceWindow()
        {
            Screen primary = Screen.PrimaryScreen;
            float scale = SystemScale();
            MinimumSize = new Size((int)(980 * scale), (int)(640 * scale));
            int[] saved = state.settings.window;
            if (saved != null)
            {
                Rectangle bounds = new Rectangle(saved[0], saved[1], saved[2], saved[3]);
                foreach (Screen screen in Screen.AllScreens)
                {
                    Rectangle visible = Rectangle.Intersect(screen.WorkingArea, bounds);
                    if (visible.Width >= 200 && visible.Height >= 120 && bounds.Width >= MinimumSize.Width && bounds.Height >= MinimumSize.Height)
                    {
                        Bounds = bounds;
                        if (state.settings.maximized) WindowState = FormWindowState.Maximized;
                        return;
                    }
                }
            }
            Rectangle area = primary.WorkingArea;
            int width = Math.Min((int)(1360 * scale), (int)(area.Width * 0.92));
            int height = Math.Min((int)(880 * scale), (int)(area.Height * 0.92));
            Bounds = new Rectangle(area.Left + (area.Width - width) / 2, area.Top + (area.Height - height) / 2, width, height);
        }

        private void RememberBounds()
        {
            if (!Visible || WindowState != FormWindowState.Normal || closing) return;
            state.settings.window = new int[] { Left, Top, Width, Height };
        }

        private void OnWindowResized()
        {
            if (closing) return;
            if (WindowState == FormWindowState.Minimized) { ApplyWorkbenchLayout(); return; }
            RememberBounds();
            if (Visible) state.settings.maximized = WindowState == FormWindowState.Maximized;
            EmitWindow();
            ApplyWorkbenchLayout();
        }

        private void Reveal()
        {
            revealFallback.Stop();
            if (revealAllowed || closing) return;
            revealAllowed = true;
            if (startHidden) { holdHidden = true; return; }
            RestorePanel();
        }

        // Test hook: show windows without taking focus (ORCA_WORKBENCH_TEST_NOACTIVATE=1).
        private static readonly bool testNoActivate = Environment.GetEnvironmentVariable("CLOUD_STUDIO_TEST_NOACTIVATE") == "1"
            || Environment.GetEnvironmentVariable("ORCA_WORKBENCH_TEST_NOACTIVATE") == "1";
        protected override bool ShowWithoutActivation { get { return testNoActivate; } }

        internal void RestorePanel()
        {
            if (closing || IsDisposed) return;
            holdHidden = false;
            ShowInTaskbar = true;
            if (!shell.Visible) shell.Visible = true; // resumes the page (polling, rendering)
            Show();
            if (WindowState == FormWindowState.Minimized) WindowState = state.settings.maximized ? FormWindowState.Maximized : FormWindowState.Normal;
            if (!testNoActivate) { Activate(); BringToFront(); }
            EmitWindow();
            ApplyWorkbenchLayout();
        }

        internal void HideToTray()
        {
            if (closing || IsDisposed) return;
            RememberBounds();
            SaveStateQuietly();
            Hide();
            holdHidden = true;
            shell.Visible = false; // lets the page pause its status polling while in the tray
            ApplyWorkbenchLayout();
            if (!state.settings.trayHintShown && tray != null)
            {
                state.settings.trayHintShown = true;
                SaveStateQuietly();
                tray.ShowBalloonTip(4000, "云端工作室仍在运行", "连接会保持。双击托盘图标可以打开窗口；要彻底退出，请右键选择“退出并断开”。", ToolTipIcon.Info);
            }
            // runtimeTimer keeps running: it renews the workbench lease.
        }

        private void SaveStateQuietly() { try { store.Save(state); } catch { } }

        // ---------- Startup ----------

        private async Task InitializeAsync()
        {
            revealFallback.Start();
            try
            {
                string shellData = Path.Combine(AppPaths.DataRoot, "ShellWebView2");
                Directory.CreateDirectory(shellData);
                CoreWebView2EnvironmentOptions options = new CoreWebView2EnvironmentOptions { Language = "zh-CN" };
                environment = await CoreWebView2Environment.CreateAsync(null, shellData, options);
                await shell.EnsureCoreWebView2Async(environment);
            }
            catch (WebView2RuntimeNotFoundException)
            {
                revealFallback.Stop();
                if (MessageBox.Show("需要 Microsoft Edge WebView2 运行时才能显示界面。是否打开微软官方下载页面？",
                        "云端工作室", MessageBoxButtons.YesNo, MessageBoxIcon.Information) == DialogResult.Yes)
                    OpenExternal("https://go.microsoft.com/fwlink/p/?LinkId=2124703");
                exitRequested = true; allowClose = true; Close();
                return;
            }
            catch
            {
                revealFallback.Stop();
                MessageBox.Show("界面组件未能启动，请重新打开程序。", "云端工作室", MessageBoxButtons.OK, MessageBoxIcon.Information);
                exitRequested = true; allowClose = true; Close();
                return;
            }
            ConfigureShell();
            shell.CoreWebView2.Navigate("https://" + ShellHost + "/index.html?theme=" + EffectiveTheme(state.settings.theme));
            if (config.Ready) runtimeTimer.Start();
            housekeeping.Start();
        }

        private void ConfigureShell()
        {
            CoreWebView2 core = shell.CoreWebView2;
            CoreWebView2Settings settings = core.Settings;
            settings.AreDevToolsEnabled = devMode;
            settings.AreBrowserAcceleratorKeysEnabled = devMode;
            settings.IsStatusBarEnabled = false;
            settings.IsZoomControlEnabled = false;
            settings.IsPinchZoomEnabled = false;
            settings.IsSwipeNavigationEnabled = false;
            settings.IsGeneralAutofillEnabled = false;
            settings.IsPasswordAutosaveEnabled = false;
            settings.AreHostObjectsAllowed = false;
            settings.AreDefaultContextMenusEnabled = true;
            core.SetVirtualHostNameToFolderMapping(ShellHost, AppPaths.UiDirectory, CoreWebView2HostResourceAccessKind.Deny);
            core.NavigationStarting += (sender, e) =>
            {
                if (!e.Uri.StartsWith("https://" + ShellHost + "/", StringComparison.OrdinalIgnoreCase)) e.Cancel = true;
            };
            core.NewWindowRequested += (sender, e) => { e.Handled = true; };
            core.ContextMenuRequested += (sender, e) =>
            {
                // Keep editing commands inside text fields; no page menu elsewhere.
                if (!e.ContextMenuTarget.IsEditable && !devMode) { e.Handled = true; return; }
                if (devMode) return;
                for (int i = e.MenuItems.Count - 1; i >= 0; i--)
                {
                    string name = e.MenuItems[i].Name;
                    if (name != "cut" && name != "copy" && name != "paste" && name != "selectAll" && name != "undo" && name != "redo")
                        e.MenuItems.RemoveAt(i);
                }
            };
            core.WebMessageReceived += OnShellMessage;
            core.NavigationCompleted += (sender, e) =>
            {
                if (!shellReady && e.IsSuccess) { shellReady = true; }
            };
            core.ProcessFailed += (sender, e) =>
            {
                if (closing) return;
                if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited) return;
                try { shell.CoreWebView2.Reload(); } catch { }
            };
        }

        // ---------- Tray ----------

        private void BuildTray()
        {
            trayMenu = new ContextMenuStrip { Font = new Font("Microsoft YaHei UI", 9F), ShowImageMargin = false };
            trayShow = new ToolStripMenuItem("显示主窗口", null, delegate { RestorePanel(); });
            trayShow.Font = new Font(trayMenu.Font, FontStyle.Bold);
            trayOpen = new ToolStripMenuItem("打开云端工作室", null, async delegate {
                RestorePanel(); Emit("navigate", new { page = "workbench" });
                try { await Dispatch("wb.open", new System.Collections.Generic.Dictionary<string, object>()); }
                catch (SafeFailure failure) { Emit("notice", new { text = failure.Message, tone = "error" }); }
                catch { Emit("notice", new { text = "连接未完成，请稍后重试。", tone = "error" }); }
            });
            trayDisconnect = new ToolStripMenuItem("断开本机工具", null, async delegate { await TrayDisconnectTools(); });
            trayExit = new ToolStripMenuItem("退出并断开", null, delegate { RequestExit(); });
            trayMenu.Items.AddRange(new ToolStripItem[] { trayShow, trayOpen, trayDisconnect, new ToolStripSeparator(), trayExit });
            trayMenu.Opening += delegate
            {
                trayOpen.Enabled = SignedIn;
                trayDisconnect.Enabled = SignedIn && backend != null && backend.Started;
                trayExit.Enabled = !closing;
            };
            // The notification area draws small icons; hand it the matching frame instead of
            // letting it shrink the large window icon.
            try { trayIcon = new Icon(Icon, SystemInformation.SmallIconSize); } catch { trayIcon = null; }
            tray = new NotifyIcon { Text = "云端工作室", Icon = trayIcon ?? Icon, ContextMenuStrip = trayMenu, Visible = true };
            tray.DoubleClick += delegate { RestorePanel(); };
            tray.BalloonTipClicked += delegate { RestorePanel(); };
        }

        private void DisposeTray()
        {
            if (tray != null) { tray.Visible = false; tray.Dispose(); tray = null; }
            if (trayIcon != null) { trayIcon.Dispose(); trayIcon = null; }
            if (trayMenu != null) { trayMenu.Dispose(); trayMenu = null; }
        }

        // ---------- Close / exit ----------

        internal void CloseRequested()
        {
            if (state.settings.closeAction == "exit") RequestExit();
            else HideToTray();
        }

        internal void RequestExit() { if (!closing && !IsDisposed) { exitRequested = true; Close(); } }

        private async void OnClosing(object sender, FormClosingEventArgs e)
        {
            if (allowClose) return;
            if (e.CloseReason == CloseReason.UserClosing && !exitRequested)
            {
                e.Cancel = true;
                CloseRequested();
                return;
            }
            if (e.CloseReason == CloseReason.WindowsShutDown || e.CloseReason == CloseReason.TaskManagerClosing)
            {
                // Never delay logoff/shutdown; best-effort disconnect only.
                if (!closing)
                {
                    Task shutdown = BeginShutdown();
                    Task observed = shutdown.ContinueWith(delegate(Task failed) { Exception ignored = failed.Exception; }, TaskContinuationOptions.OnlyOnFaulted);
                }
                allowClose = true;
                if (backend != null) backend.Dispose(); // releases the owned process job
                DisposeTray();
                return;
            }
            e.Cancel = true;
            if (closing) return;
            // Keep the current look for the next start (bounded; never delays exit much).
            try { await Task.WhenAny(CaptureSnapshotAsync(true), Task.Delay(800)); } catch { }
            try { await BeginShutdown(); }
            finally
            {
                allowClose = true;
                if (applyUpdateOnExit) { try { updates.ApplyAfterExit(); } catch { } }
                if (!IsDisposed) Close();
            }
        }

        private Task BeginShutdown()
        {
            closing = true;
            try { lifetime.Cancel(); } catch { }
            RememberBounds();
            SaveStateQuietly();
            if (runtime != null) runtime.BeginClosing();
            runtimeTimer.Stop(); housekeeping.Stop();
            EmitSafe("closing", new { });
            Task localShutdown = backend == null ? Task.FromResult(0) : backend.Shutdown();
            Task cloudShutdown = runtime == null ? Task.FromResult(0) : DisconnectRuntimeOnExit();
            Task secondaryShutdown = secondary == null ? Task.FromResult(0) : secondary.CloseAsync();
            return Task.WhenAll(localShutdown, cloudShutdown, secondaryShutdown);
        }

        private async Task DisconnectRuntimeOnExit()
        {
            try { await runtime.DisconnectAsync(); } catch { }
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && !resourcesDisposed)
            {
                resourcesDisposed = true;
                DisposeTray();
                UnhookSystemTheme();
                runtimeTimer.Dispose(); housekeeping.Dispose(); revealFallback.Dispose(); snapshotTimer.Dispose();
                if (runtime != null) runtime.Dispose();
                if (api != null) api.Dispose();
                if (secondary != null) secondary.Dispose();
                if (backend != null) backend.Dispose();
                if (tenantAuth != null) tenantAuth.Dispose();
                instanceInventory.Dispose();
                instanceCreation.Dispose();
                accountManagement.Dispose();
                sessionLifetime.Dispose();
                lifetime.Dispose();
            }
            base.Dispose(disposing);
        }

        internal static void OpenExternal(string url)
        {
            Uri target;
            if (!Uri.TryCreate(url, UriKind.Absolute, out target) || (target.Scheme != Uri.UriSchemeHttps && target.Scheme != Uri.UriSchemeHttp) ||
                LauncherConfig.ContainsControl(url)) return;
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(target.AbsoluteUri) { UseShellExecute = true }); }
            catch { }
        }
    }
}
