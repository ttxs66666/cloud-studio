using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace OrcaWorkbench
{
    internal sealed partial class MainForm
    {
        private SecondaryWorkbenchContext secondary;
        private bool HasT3Workbench { get { return accountSession != null && accountSession.profile.HasT3; } }
        private bool HasDualWorkbench { get { return accountSession != null && accountSession.profile.HasOrca && accountSession.profile.HasT3; } }

        private object[] WorkbenchesDto()
        {
            if (!SignedIn) return new object[0];
            List<object> result = new List<object>();
            if (accountSession.profile.HasOrca)
                result.Add(new { id = "orca", kind = "orca", displayName = HasDualWorkbench ? "Orca 工作室" : "Orca", mobilePairing = true });
            if (HasT3Workbench)
                result.Add(new { id = "t3", kind = "t3", displayName = "T3 Code", mobilePairing = true });
            return result.ToArray();
        }

        private Task<string> CallChannel(string id, string method, object parameters = null)
        {
            Dictionary<string, object> args = parameters == null ? new Dictionary<string, object>() :
                Json.Read<Dictionary<string, object>>(Json.Write(parameters));
            args["channel_id"] = id;
            return backend.Call("channel_" + method, args);
        }

        private async Task<object> DispatchSecondary(string workbenchId, string cmd, Dictionary<string, object> args)
        {
            if (!HasT3Workbench || secondary == null) throw new SafeFailure("此账号没有 T3 Code 工作室权限。");
            return await secondary.Dispatch(cmd, args);
        }

        // Independent WebView environment, local status, phone offer and operation
        // state for the T3 Code studio. Shares account lifetime and owned backend.
        private sealed class SecondaryWorkbenchContext : IDisposable
        {
            private readonly MainForm owner;
            private readonly LauncherConfig config;
            private readonly T3LaunchClient client;
            private readonly CancellationToken cancellation;
            private readonly string id = "t3", label = "T3 Code";
            private readonly string installationId = Guid.NewGuid().ToString("N");
            private CoreWebView2Environment environment;
            private WebView2 view;
            private bool disposed, localBusy, webBusy, loaded, ready, foreground, overlay;
            private Task initialize;
            private int webGeneration, mobileGeneration;
            private string error = "", mobileUrl, workspace;
            private DateTimeOffset? mobileExpiry;
            private object lastLocal;
            private string phase = "Idle";

            public SecondaryWorkbenchContext(MainForm owner, TenantProfile profile, CancellationToken cancellation)
            {
                this.owner = owner; this.cancellation = cancellation;
                config = profile.Configuration(); client = new T3LaunchClient(config);
            }
            public string Id { get { return id; } }
            private LocalBackend Backend { get { return owner.backend; } }
            private Task<string> CallLocal(string method, object parameters = null)
            {
                Dictionary<string, object> args = parameters == null ? new Dictionary<string, object>() :
                    Json.Read<Dictionary<string, object>>(Json.Write(parameters));
                args["channel_id"] = "t3";
                return Backend.Call("channel_" + method, args);
            }
            private async Task<BackendStatus> ReadLocalStatus()
            {
                BackendStatus status = Json.Read<BackendStatus>(await CallLocal("status"));
                Check();
                if (status == null) throw new SafeFailure("T3 Code 本机状态暂不可用。");
                workspace = status.workspace;
                return status;
            }
            public void Refresh(TenantProfile profile)
            { config.invite = profile.accessToken; config.deviceRegistrationKey = profile.accessToken; }
            public object WebDto()
            {
                string title = ""; bool back = false, forward = false;
                try { if (view?.CoreWebView2 != null && loaded) { title = Clean(view.CoreWebView2.DocumentTitle, 120); back = view.CoreWebView2.CanGoBack; forward = view.CoreWebView2.CanGoForward; } } catch { }
                return new { busy = webBusy, loaded, ready, navigating = loaded && !ready, crashed = false, canBack = back, canForward = forward, title, error, notice = "" };
            }
            public object RuntimeDto() { return new { phase, remaining = 0, canDisconnect = loaded }; }
            private void EmitWeb()
            {
                if (disposed) return;
                owner.Emit("workbench", new { workbenchId = id, data = WebDto() });
                owner.Emit("runtime", new { workbenchId = id, data = RuntimeDto() });
            }
            private void Check()
            {
                cancellation.ThrowIfCancellationRequested();
                if (disposed) throw new SafeFailure("T3 Code 已关闭。");
                owner.RequireAccount();
            }
            private async Task Initialize()
            {
                if (view?.CoreWebView2 != null) return;
                if (initialize != null) { await initialize; return; }
                initialize = InitializeCore();
                try { await initialize; }
                catch
                {
                    if (view != null) { owner.Controls.Remove(view); view.Dispose(); view = null; }
                    initialize = null; environment = null; throw;
                }
            }
            private async Task InitializeCore()
            {
                string profilePath = AppPaths.NewT3WebViewProfile(AppPaths.DataRoot);
                environment = await CoreWebView2Environment.CreateAsync(null, profilePath,
                    new CoreWebView2EnvironmentOptions { Language = "zh-CN" });
                Check();
                view = new WebView2 { Visible = false, DefaultBackgroundColor = ThemeCanvas(EffectiveTheme(owner.state.settings.theme)) };
                owner.Controls.Add(view); IntPtr handle = view.Handle;
                await view.EnsureCoreWebView2Async(environment); Check();
                CoreWebView2 core = view.CoreWebView2;
                core.Settings.IsWebMessageEnabled = false; core.Settings.AreHostObjectsAllowed = false;
                core.Settings.IsPasswordAutosaveEnabled = false; core.Settings.IsGeneralAutofillEnabled = false;
                core.Settings.AreDevToolsEnabled = owner.devMode; core.Settings.IsStatusBarEnabled = false;
                core.NavigationStarting += (sender, e) =>
                {
                    if (disposed || view?.CoreWebView2 != core) { e.Cancel = true; return; }
                    if (e.Uri == "about:blank" || config.IsSameOrigin(e.Uri)) { ready = false; EmitWeb(); return; }
                    e.Cancel = true; if (e.IsUserInitiated) OpenExternal(e.Uri);
                };
                core.NavigationCompleted += (sender, e) =>
                {
                    if (disposed || view?.CoreWebView2 != core || !loaded || core.Source == "about:blank") return;
                    if (!e.IsSuccess && e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled) return;
                    ready = loaded = e.IsSuccess;
                    phase = e.IsSuccess ? "Opened" : "Idle";
                    error = e.IsSuccess ? "" : "T3 Code 页面没有加载成功，请重新加载。";
                    ApplyLayout(); EmitWeb();
                };
                core.HistoryChanged += (sender, e) => { if (!disposed && view?.CoreWebView2 == core && loaded) EmitWeb(); };
                core.DocumentTitleChanged += (sender, e) => { if (!disposed && view?.CoreWebView2 == core && loaded) EmitWeb(); };
                core.NewWindowRequested += (sender, e) => { e.Handled = true; if (!disposed && view?.CoreWebView2 == core && e.IsUserInitiated) OpenExternal(e.Uri); };
                core.PermissionRequested += (sender, e) =>
                {
                    if (disposed || view?.CoreWebView2 != core || !config.IsSameOrigin(e.Uri)) e.State = CoreWebView2PermissionState.Deny;
                };
                core.ProcessFailed += (sender, e) => { if (!disposed && view?.CoreWebView2 == core) { ready = loaded = false; phase = "Idle"; error = "T3 Code 页面停止响应，请重新连接。"; ApplyLayout(); EmitWeb(); } };
            }
            private void CheckWeb(int generation)
            {
                Check();
                if (generation != webGeneration) throw new OperationCanceledException();
            }
            private async Task ReleaseViewAsync(bool clearSession)
            {
                if (view != null)
                {
                    view.Visible = false;
                    try
                    {
                        if (view.CoreWebView2 != null)
                        {
                            if (clearSession) view.CoreWebView2.CookieManager.DeleteAllCookies();
                            view.CoreWebView2.Navigate("about:blank");
                            if (clearSession) await Task.WhenAny(view.CoreWebView2.Profile.ClearBrowsingDataAsync(), Task.Delay(5000));
                        }
                    }
                    catch { }
                    owner.Controls.Remove(view); view.Dispose(); view = null;
                }
                initialize = null; environment = null;
            }
            private async Task<object> Open(bool reset = false)
            {
                if (webBusy) return WebDto();
                if (loaded && !reset && view?.CoreWebView2 != null) { phase = "Opened"; ApplyLayout(); return WebDto(); }
                int generation = ++webGeneration;
                webBusy = true; phase = "Connecting"; error = ""; EmitWeb();
                try
                {
                    if (reset && view != null) { loaded = ready = false; await ReleaseViewAsync(true); CheckWeb(generation); }
                    T3LaunchReply reply = await client.Launch(installationId, "runtime", cancellation); CheckWeb(generation);
                    await Initialize(); CheckWeb(generation);
                    loaded = true; ready = false; view.CoreWebView2.Navigate(reply.url); ApplyLayout();
                    return WebDto();
                }
                catch (SafeFailure failure) when (generation == webGeneration) { phase = loaded && ready ? "Opened" : "Idle"; error = failure.Message; throw; }
                catch (System.Net.Http.HttpRequestException failure) when (generation == webGeneration) { phase = loaded && ready ? "Opened" : "Idle"; error = NetworkPolicy.Explain(failure); throw new SafeFailure(error); }
                catch (OperationCanceledException) when (generation == webGeneration) { phase = loaded && ready ? "Opened" : "Idle"; error = "T3 Code 连接已取消或超时。"; throw new SafeFailure(error); }
                catch (Exception) when (generation == webGeneration) { phase = loaded && ready ? "Opened" : "Idle"; error = "T3 Code 页面未能打开，请重新连接。"; throw new SafeFailure(error); }
                finally { if (generation == webGeneration) { webBusy = false; EmitWeb(); } }
            }
            private async Task<object> Disconnect(bool clearSession = true)
            {
                webGeneration++; webBusy = false; overlay = false;
                loaded = ready = false; phase = "Disconnected"; error = "";
                await ReleaseViewAsync(clearSession);
                EmitWeb(); return WebDto();
            }
            public async Task CloseAsync(bool clearSession = true) { await Disconnect(clearSession); Dispose(); }
            public void HideForeground() { foreground = false; ApplyLayout(); }
            public void RefreshLayout() { ApplyLayout(); }
            public void ApplyTheme(Color canvas) { if (view != null && !view.IsDisposed) view.DefaultBackgroundColor = canvas; }
            private Rectangle bounds;
            private void SetLayout(Dictionary<string, object> args)
            {
                foreground = Bool(args, "visible");
                double dpr = Num(args, "dpr"); if (dpr < .5 || dpr > 8) dpr = Native.DpiOf(owner.Handle) / 96.0;
                if (foreground) bounds = new Rectangle(owner.shell.Left + (int)(Num(args, "x") * dpr), owner.shell.Top + (int)(Num(args, "y") * dpr),
                    Math.Max(16, (int)(Num(args, "w") * dpr)), Math.Max(16, (int)(Num(args, "h") * dpr)));
                ApplyLayout();
            }
            private void ApplyLayout()
            {
                if (view == null || view.IsDisposed) return;
                if (bounds.Width >= 16) view.Bounds = bounds;
                view.Visible = loaded && ready && bounds.Width >= 16 && owner.Visible && owner.WindowState != FormWindowState.Minimized;
                if (view.Visible && foreground && !overlay) { if (owner.Controls.GetChildIndex(view) != 0) view.BringToFront(); }
                else { if (view.ContainsFocus) owner.shell.Focus(); if (owner.Controls.GetChildIndex(view) < owner.Controls.GetChildIndex(owner.shell)) view.SendToBack(); }
            }
            private async Task<object> SetOverlay(bool on, bool prepare)
            {
                if (prepare)
                {
                    byte[] jpeg = null;
                    if (on && !overlay && view?.CoreWebView2 != null && view.Visible)
                        try { jpeg = await CapturePreviewBounded(view.CoreWebView2); } catch { }
                    Check();
                    return new { preview = jpeg != null && jpeg.Length < 12 * 1024 * 1024 ? "data:image/jpeg;base64," + Convert.ToBase64String(jpeg) : "" };
                }
                overlay = on; ApplyLayout(); return new { preview = "" };
            }
            private async Task<object> LocalStatus()
            {
                Check();
                if (localBusy && lastLocal != null) return lastLocal;
                try { lastLocal = owner.LocalDto(await ReadLocalStatus(), localBusy); return lastLocal; }
                catch (SafeFailure failure) { return new { blocked = true, reason = "error", message = failure.Message, busy = localBusy }; }
            }
            private async Task<object> Local(string method, object args = null)
            {
                Check(); if (localBusy) throw new SafeFailure("T3 Code 的上一个本机操作还在进行。");
                if (!owner.backend.Started && owner.LegacyIsRunning) throw new SafeFailure(LegacyText);
                localBusy = true;
                try
                {
                    await CallLocal(method, args);
                    Check();
                    localBusy = false;
                    object local = await LocalStatus();
                    return new { status = local, workbenchId = id, message = label + " 的本机状态已更新。" };
                }
                finally { localBusy = false; }
            }
            public async Task<object> Dispatch(string cmd, Dictionary<string, object> args)
            {
                Check();
                switch (cmd)
                {
                    case "wb.open": return await Open(Bool(args, "reset"));
                    case "wb.disconnect": return await Disconnect();
                    case "wb.layout": SetLayout(args); return null;
                    case "wb.snapshot": return new { image = "", bg = "", w = 0, h = 0, dpr = 1 };
                    case "wb.overlay": return await SetOverlay(Bool(args, "on"), Bool(args, "prepare"));
                    case "wb.reload": if (view?.CoreWebView2 != null && loaded) view.CoreWebView2.Reload(); return null;
                    case "wb.back": if (view?.CoreWebView2?.CanGoBack == true) view.CoreWebView2.GoBack(); return null;
                    case "wb.forward": if (view?.CoreWebView2?.CanGoForward == true) view.CoreWebView2.GoForward(); return null;
                    case "wb.home": if (view?.CoreWebView2 != null && loaded) { view.CoreWebView2.Navigate(config.baseUrl + "/"); return null; } return await Open();
                    case "wb.devtools": if (owner.devMode) view?.CoreWebView2?.OpenDevToolsWindow(); return null;
                    case "wb.reveal": if (loaded) { ready = true; ApplyLayout(); EmitWeb(); } return null;
                    case "local.status": return await LocalStatus();
                    case "local.register":
                        string name = Str(args, "name", 80).Trim(); if (name.Length == 0) throw new SafeFailure("请填写电脑名称。");
                        return await Local("register_device", new { name, registration_key = config.deviceRegistrationKey });
                    case "local.connect": return await Local("connect");
                    case "local.disconnect": return await Local("disconnect");
                    case "local.stopTasks": return await Local("stop_tasks");
                    case "local.resetControl": return await Local("reset_control");
                    case "local.desktop": return await Local("desktop", new { enabled = Bool(args, "enabled") });
                    case "local.authMode": return await Local("set_auth_mode", new { mode = Str(args, "mode", 16) });
                    case "local.localAccess": return await Local("set_local_access", new { enabled = Bool(args, "enabled") });
                    case "local.setWorkspace": return await Local("set_workspace", new { path = Str(args, "path", 1024) });
                    case "local.pickWorkspace": return new { path = FolderPicker.Pick(owner.Handle, "选择 " + label + " 的工作目录", workspace) ?? "" };
                    case "local.totpSetup": return await owner.TotpSetupAsync();
                    case "local.totpConfirm":
                        await owner.TotpConfirmAsync(Str(args, "code", 16));
                        return new { status = await LocalStatus(), workbenchId = id, message = "共享验证器已绑定。" };
                    case "mobile.generate":
                        int mobileRequest = ++mobileGeneration;
                        T3LaunchReply reply = await client.Launch(Guid.NewGuid().ToString("N"), "mobile", cancellation); Check();
                        if (mobileRequest != mobileGeneration) throw new SafeFailure("此手机连接已被较新的请求替换。");
                        mobileUrl = reply.pairingUrl; DateTimeOffset expiry;
                        PairingData.TryReadExpiry(reply.expiresAt, out expiry); mobileExpiry = expiry;
                        return new { claimed = false, qr = PairingData.PngDataUrl(reply.qrPngBase64), expiresAt = expiry.ToUnixTimeMilliseconds() };
                    case "mobile.copy":
                        if (String.IsNullOrEmpty(mobileUrl) || !mobileExpiry.HasValue || mobileExpiry <= DateTimeOffset.UtcNow) throw new SafeFailure("T3 Code 手机配对码已过期，请重新生成。");
                        Clipboard.SetText(mobileUrl); return new { message = "已复制 T3 Code 手机连接。" };
                    case "app.openMobileHelp": throw new SafeFailure("请在手机浏览器打开 T3 Code 配对连接；Orca Mobile 配对码用于 Orca 工作室。");
                    case "app.openFolder":
                        string path = Str(args, "which", 16) == "workspace" ? workspace : Path.Combine(Backend.Root, "channels", "t3");
                        if (String.IsNullOrEmpty(path) || !Directory.Exists(path)) throw new SafeFailure("这个文件夹还不存在。");
                        System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("explorer.exe", LocalBackend.Quote(path)) { UseShellExecute = true }); return null;
                }
                throw new SafeFailure("T3 Code 暂不支持这个操作。");
            }
            public void Dispose()
            {
                if (disposed) return; disposed = true; mobileUrl = null; mobileExpiry = null; lastLocal = null;
                if (view != null) { owner.Controls.Remove(view); view.Dispose(); view = null; }
                client.Dispose();
            }
        }
    }
}
