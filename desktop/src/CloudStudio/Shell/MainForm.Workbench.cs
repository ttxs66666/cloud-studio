using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net.Http;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace OrcaWorkbench
{
    // The cloud workbench, embedded. Same broker flow as the original launcher
    // (launch -> lease heartbeats -> disconnect), but the returned address is
    // loaded here instead of in the system browser. This view has no bridge to
    // native code and may only show pages from the configured server.
    internal sealed partial class MainForm
    {
        private sealed class Layout { public bool visible; public double x, y, w, h, dpr, r; }

        private WebView2 workbench;
        private Task workbenchInit;
        private readonly Layout wbLayout = new Layout();
        private bool wbOverlay, wbLoaded, wbBusy, wbCrashed, wbNavigating;
        // wbReady: the loaded page has rendered its content. Until then the native view
        // stays hidden and the page shows the last saved look of the workbench instead.
        private bool wbReady;
        private int readyGeneration;
        private string pageBg = "";
        private int lastProbeText;
        private SnapshotMeta snapshotMeta;
        private bool capturing;
        private DateTime lastSnapshotAt = DateTime.MinValue;
        private string wbError = "", wbNotice = "";
        private string regionKey;
        private string lastRuntimeJson, lastWorkbenchJson;
        private bool tickBusy;
        private readonly System.Threading.SemaphoreSlim wbThemeGate = new System.Threading.SemaphoreSlim(1, 1);
        private CoreWebView2 wbThemeCore;
        private string wbThemeScriptId, wbThemeSkin;

        private async Task UpdateWorkbenchThemeAsync(bool updateDocument)
        {
            await wbThemeGate.WaitAsync();
            try
            {
                CoreWebView2 core = workbench == null ? null : workbench.CoreWebView2;
                if (core == null || closing || !SignedIn) return;
                string effective = EffectiveTheme(state.settings.theme);
                if (core == wbThemeCore && effective == wbThemeSkin) return;
                string source = File.ReadAllText(Path.Combine(AppPaths.UiDirectory, "workbench-boot.js"))
                    .Replace("__ORCA_LAUNCH_THEME__", Json.Write(effective));
                source = "if (location.origin === " + Json.Write(config.baseUrl) + ") {\n" + source + "\n}";
                if (core == wbThemeCore && wbThemeScriptId != null) core.RemoveScriptToExecuteOnDocumentCreated(wbThemeScriptId);
                string id = await core.AddScriptToExecuteOnDocumentCreatedAsync(source);
                if (workbench == null || workbench.CoreWebView2 != core || closing) return;
                wbThemeCore = core; wbThemeScriptId = id; wbThemeSkin = effective;
                if (updateDocument && core.Source != "about:blank") await core.ExecuteScriptAsync(source);
            }
            catch (Exception failure) { Trace.Write("theme bootstrap failed " + failure.GetType().Name); }
            finally { wbThemeGate.Release(); }
        }

        private async Task RuntimeTick()
        {
            if (closing || runtime == null || tickBusy) return;
            tickBusy = true;
            int generation = accountGeneration;
            RuntimeSession active = runtime;
            try
            {
                if (!await RefreshExpiringAccessAsync() || generation != accountGeneration || runtime != active) return;
                await active.TickAsync();
            }
            catch { }
            finally { tickBusy = false; }
            if (!closing && !IsDisposed) EmitRuntimeIfChanged();
        }

        private object RuntimeDto()
        {
            RuntimeSnapshot snapshot = runtime == null ? new RuntimeSnapshot { Phase = RuntimePhase.Idle } : runtime.Snapshot;
            return new { phase = snapshot.Phase.ToString(), remaining = snapshot.RemainingSeconds, canDisconnect = snapshot.CanDisconnect };
        }

        private void EmitRuntimeIfChanged()
        {
            object dto = RuntimeDto();
            string json = Json.Write(dto);
            if (json == lastRuntimeJson) return;
            lastRuntimeJson = json;
            Emit("runtime", dto);
        }

        private object WorkbenchDto()
        {
            CoreWebView2 core = workbench == null ? null : workbench.CoreWebView2;
            string title = "";
            bool back = false, forward = false;
            if (core != null && wbLoaded)
            {
                try { title = Clean(core.DocumentTitle, 120); back = core.CanGoBack; forward = core.CanGoForward; } catch { }
            }
            return new { busy = wbBusy, loaded = wbLoaded, ready = wbLoaded && wbReady, navigating = wbNavigating, crashed = wbCrashed,
                canBack = back, canForward = forward, title = title, error = wbError, notice = wbNotice };
        }

        private void EmitWorkbench()
        {
            if (closing) return;
            object dto = WorkbenchDto();
            string json = Json.Write(dto);
            if (json == lastWorkbenchJson) return;
            lastWorkbenchJson = json;
            Emit("workbench", dto);
        }

        private async Task EnsureWorkbenchAsync()
        {
            RequireAccount();
            int generation = accountGeneration;
            if (workbenchInit == null)
            {
                if (tenantEnvironment == null)
                    tenantEnvironment = await CoreWebView2Environment.CreateAsync(null, tenantBrowserRoot,
                        new CoreWebView2EnvironmentOptions { Language = "zh-CN" });
                RequireGeneration(generation);
                workbench = new WebView2 { Visible = false, DefaultBackgroundColor = ThemeCanvas(EffectiveTheme(state.settings.theme)), TabIndex = 1 };
                Controls.Add(workbench);
                workbench.BringToFront();
                IntPtr handle = workbench.Handle; // initialization needs a window handle even while hidden
                workbenchInit = workbench.EnsureCoreWebView2Async(tenantEnvironment);
            }
            await workbenchInit;
            RequireGeneration(generation);
            if (workbench.CoreWebView2 != null && !workbenchConfigured) ConfigureWorkbench();
            await UpdateWorkbenchThemeAsync(false);
            RequireGeneration(generation);
        }

        private bool workbenchConfigured;
        private void ConfigureWorkbench()
        {
            workbenchConfigured = true;
            CoreWebView2 core = workbench.CoreWebView2;
            int account = accountGeneration;
            Func<bool> current = () => account == accountGeneration && SignedIn && workbench != null && workbench.CoreWebView2 == core;
            CoreWebView2Settings settings = core.Settings;
            settings.AreDevToolsEnabled = devMode;
            settings.IsStatusBarEnabled = false;
            settings.AreHostObjectsAllowed = false;
            settings.IsWebMessageEnabled = false;
            settings.IsGeneralAutofillEnabled = false;
            settings.IsPasswordAutosaveEnabled = false;
            settings.AreDefaultContextMenusEnabled = true;
            settings.AreBrowserAcceleratorKeysEnabled = true;
            settings.IsZoomControlEnabled = true;

            core.NavigationStarting += (sender, e) =>
            {
                if (!current()) { e.Cancel = true; return; }
                if (e.Uri == "about:blank" || config.IsSameOrigin(e.Uri)) { wbNavigating = true; EmitWorkbench(); return; }
                e.Cancel = true;
                if (e.IsUserInitiated) OpenExternal(e.Uri);
            };
            // A new document is about to replace the old one: hide the view until it has
            // content (not raised for downloads, same-page changes or failed navigations).
            core.ContentLoading += (sender, e) =>
            {
                if (!current()) return;
                if (e.IsErrorPage || core.Source == "about:blank") return;
                Trace.Write("content-loading");
                wbReady = false;
                readyGeneration++;
                ApplyWorkbenchLayout();
                EmitWorkbench();
            };
            core.NavigationCompleted += (sender, e) =>
            {
                if (!current()) return;
                wbNavigating = false;
                Trace.Write("navigation-completed success=" + e.IsSuccess + " status=" + e.WebErrorStatus);
                if (!e.IsSuccess && e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled && wbLoaded)
                {
                    wbError = "工作台页面没有加载成功（" + Describe(e.WebErrorStatus) + "）。检查网络后点“重新加载”。";
                    RevealWorkbench("error-page"); // show the browser's error page instead of a stale picture
                }
                else if (e.IsSuccess) wbError = "";
                if (core.Source != "about:blank" && !wbReady && (e.IsSuccess || e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled))
                    WatchReadiness();
                EmitWorkbench();
            };
            core.HistoryChanged += delegate { if (current()) EmitWorkbench(); };
            core.DocumentTitleChanged += delegate { if (current()) EmitWorkbench(); };
            core.NewWindowRequested += (sender, e) => { if (current()) OnWorkbenchNewWindow(sender, e); else e.Handled = true; };
            core.PermissionRequested += (sender, e) =>
            {
                if (!current()) { e.State = CoreWebView2PermissionState.Deny; return; }
                if (!config.IsSameOrigin(e.Uri)) { e.State = CoreWebView2PermissionState.Deny; return; }
                if (e.PermissionKind == CoreWebView2PermissionKind.ClipboardRead) e.State = CoreWebView2PermissionState.Allow;
            };
            core.ProcessFailed += (sender, e) =>
            {
                if (closing || !current()) return;
                if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited ||
                    e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessUnresponsive ||
                    e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited)
                {
                    wbCrashed = true;
                    wbError = "工作台页面停止响应了。点“重新加载”恢复。";
                    EmitWorkbench();
                }
            };
        }

        private static string Describe(CoreWebView2WebErrorStatus status)
        {
            switch (status)
            {
                case CoreWebView2WebErrorStatus.ConnectionAborted:
                case CoreWebView2WebErrorStatus.ConnectionReset:
                case CoreWebView2WebErrorStatus.Disconnected:
                case CoreWebView2WebErrorStatus.CannotConnect: return "无法连接服务器";
                case CoreWebView2WebErrorStatus.HostNameNotResolved: return "无法解析服务器地址";
                case CoreWebView2WebErrorStatus.Timeout: return "连接超时";
                case CoreWebView2WebErrorStatus.CertificateCommonNameIsIncorrect:
                case CoreWebView2WebErrorStatus.CertificateExpired:
                case CoreWebView2WebErrorStatus.ClientCertificateContainsErrors:
                case CoreWebView2WebErrorStatus.CertificateRevoked:
                case CoreWebView2WebErrorStatus.CertificateIsInvalid: return "HTTPS 证书校验失败";
                default: return "网络错误";
            }
        }

        private async void OnWorkbenchNewWindow(object sender, CoreWebView2NewWindowRequestedEventArgs e)
        {
            int generation = accountGeneration;
            string uri = e.Uri;
            if (!config.IsSameOrigin(uri))
            {
                e.Handled = true;
                if (e.IsUserInitiated) OpenExternal(uri);
                return;
            }
            CoreWebView2Deferral deferral = e.GetDeferral();
            try
            {
                RequireGeneration(generation);
                PopupForm popup = new PopupForm(config, Icon);
                accountPopups.Add(popup);
                popup.FormClosed += delegate { accountPopups.Remove(popup); };
                popup.Show(this);
                await popup.InitializeAsync(tenantEnvironment, devMode);
                RequireGeneration(generation);
                e.NewWindow = popup.View.CoreWebView2;
                e.Handled = true;
            }
            catch { e.Handled = true; }
            finally { deferral.Complete(); }
        }

        // silent: background preload at startup; a failure is not shown as an error, so the
        // workbench page simply tries again when it is opened.
        internal async Task<object> OpenWorkbenchAsync(bool reset, bool silent = false)
        {
            RequireAccount();
            int generation = accountGeneration;
            if (wbBusy || closing) return WorkbenchDto();
            Trace.Write("open reset=" + reset + " silent=" + silent + " loaded=" + wbLoaded + " ready=" + wbReady);
            wbBusy = true; wbError = ""; wbNotice = reset ? "正在重新配对工作台…" : "正在连接云端工作台…";
            EmitWorkbench();
            try
            {
                try { store.Save(state); }
                catch { throw new SafeFailure("无法保存本机连接状态，请确认磁盘空间后重试。"); }
                bool wasConnected = runtime.Snapshot.Phase == RuntimePhase.Connected;
                Task<RuntimeLaunchResult> pending = runtime.ConnectAsync(reset, orcaBrowserNeedsPair);
                EmitRuntimeIfChanged();
                RuntimeLaunchResult result = await pending;
                RequireGeneration(generation);
                EmitRuntimeIfChanged();
                if (result == null || closing || !runtime.CanOpen(result.SessionId)) { wbNotice = ""; return WorkbenchDto(); }
                string target = result.Reply.url;
                if (!config.IsSameOrigin(target)) throw new SafeFailure("连接地址校验失败，请联系提供者。");
                await EnsureWorkbenchAsync();
                RequireGeneration(generation);
                if (closing) return WorkbenchDto();
                CoreWebView2 core = workbench.CoreWebView2;
                Uri parsed = new Uri(target);
                bool pairing = parsed.Fragment.Length > 1;
                if (pairing || reset || !wbLoaded || wbCrashed)
                {
                    await CaptureSnapshotAsync(true); // keep the current look for the reload
                    BeginHiddenLoad();
                    // A pairing fragment is read when the page starts, so load it as a
                    // fresh document rather than a same-page fragment change.
                    if (pairing && wbLoaded) await NavigateAndWait(core, "about:blank");
                    wbCrashed = false;
                    core.Navigate(target);
                    if (pairing) orcaBrowserNeedsPair = false;
                }
                else if (!wasConnected)
                {
                    await CaptureSnapshotAsync(true);
                    BeginHiddenLoad();
                    core.Reload(); // a renewed lease: let the page reconnect cleanly
                }
                wbLoaded = true;
                wbNotice = "";
                ApplyWorkbenchLayout();
                return WorkbenchDto();
            }
            catch (SafeFailure failure) { wbError = silent ? "" : failure.Message; throw; }
            catch (HttpRequestException failure) { string text = NetworkPolicy.Explain(failure); wbError = silent ? "" : text; throw new SafeFailure(text); }
            catch (OperationCanceledException) { wbError = silent ? "" : "连接超时，请稍后重试。"; throw new SafeFailure("连接超时，请稍后重试。"); }
            finally
            {
                wbBusy = false;
                if (!String.IsNullOrEmpty(wbError)) wbNotice = "";
                if (!IsDisposed) { EmitWorkbench(); EmitRuntimeIfChanged(); }
            }
        }

        private static Task NavigateAndWait(CoreWebView2 core, string uri)
        {
            TaskCompletionSource<bool> done = new TaskCompletionSource<bool>();
            EventHandler<CoreWebView2NavigationCompletedEventArgs> handler = null;
            handler = (sender, e) => { core.NavigationCompleted -= handler; done.TrySetResult(true); };
            core.NavigationCompleted += handler;
            core.Navigate(uri);
            return Task.WhenAny(done.Task, Task.Delay(3000));
        }

        private async Task<object> DisconnectWorkbenchAsync()
        {
            if (runtime == null) return WorkbenchDto();
            wbBusy = true; wbNotice = "正在断开工作台…"; EmitWorkbench();
            try
            {
                Task<DisconnectOutcome> pending = runtime.DisconnectAsync();
                EmitRuntimeIfChanged();
                DisconnectOutcome outcome = await pending;
                UnloadWorkbench();
                wbError = "";
                wbNotice = outcome == DisconnectOutcome.Unconfirmed ? "断开未获确认，最多 65 秒后自动断开。" :
                    outcome == DisconnectOutcome.Superseded ? "这个窗口已停止续租，另一个窗口的连接不受影响。" : "";
                return WorkbenchDto();
            }
            finally
            {
                wbBusy = false;
                if (!IsDisposed) { EmitWorkbench(); EmitRuntimeIfChanged(); }
            }
        }

        private void UnloadWorkbench()
        {
            wbLoaded = false; wbCrashed = false; wbReady = false; readyGeneration++;
            if (workbench != null && workbench.CoreWebView2 != null)
            {
                try { workbench.CoreWebView2.Navigate("about:blank"); } catch { }
            }
            ApplyWorkbenchLayout();
        }

        private async Task WorkbenchCommand(string command)
        {
            CoreWebView2 core = workbench == null ? null : workbench.CoreWebView2;
            if (core == null || !wbLoaded) return;
            await UpdateWorkbenchThemeAsync(false);
            switch (command)
            {
                case "reload":
                    await CaptureSnapshotAsync(true);
                    BeginHiddenLoad();
                    if (wbCrashed) { wbCrashed = false; wbError = ""; core.Navigate(config.baseUrl + "/"); }
                    else core.Reload();
                    break;
                case "back": if (core.CanGoBack) core.GoBack(); break;
                case "forward": if (core.CanGoForward) core.GoForward(); break;
                case "home":
                    await CaptureSnapshotAsync(true);
                    BeginHiddenLoad();
                    core.Navigate(config.baseUrl + "/");
                    break;
                case "devtools": if (devMode) core.OpenDevToolsWindow(); break;
            }
            EmitWorkbench();
        }

        // ---------- load hidden, reveal when the page has content ----------

        private void BeginHiddenLoad()
        {
            wbReady = false;
            readyGeneration++;
            ApplyWorkbenchLayout();
            EmitWorkbench();
        }

        private sealed class Probe { public int t; public int n; public string bg; public bool pairing, editor, alert; }

        private async Task<Probe> ProbeAsync()
        {
            CoreWebView2 core = workbench == null ? null : workbench.CoreWebView2;
            if (core == null) return null;
            const string script = @"(() => {
  const b = document.body;
  if (!b) return { t: 0, n: 0, bg: '' };
  const pick = (el) => { for (; el && el.nodeType === 1; el = el.parentElement) { const c = getComputedStyle(el).backgroundColor; if (c && c !== 'transparent' && !/,\s*0\)$/.test(c)) return c; } return ''; };
  const mid = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
  const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  return { t: (b.innerText || '').length, n: document.getElementsByTagName('*').length,
           pairing: visible(document.getElementById('web-runtime-name')) && visible(document.getElementById('web-runtime-pairing-code')),
           editor: visible(document.querySelector('.monaco-editor, .xterm, [data-panel-group]')),
           alert: Array.from(document.querySelectorAll('[role=alert]')).some(visible),
           bg: pick(mid) || pick(b) || getComputedStyle(document.documentElement).backgroundColor };
})()";
            try
            {
                Dictionary<string, object> value = Json.Read<Dictionary<string, object>>(await core.ExecuteScriptAsync(script));
                if (value == null) return null;
                return new Probe { t = Convert.ToInt32(value["t"]), n = Convert.ToInt32(value["n"]), bg = value["bg"] as string,
                    pairing = value.ContainsKey("pairing") && Convert.ToBoolean(value["pairing"]),
                    editor = value.ContainsKey("editor") && Convert.ToBoolean(value["editor"]),
                    alert = value.ContainsKey("alert") && Convert.ToBoolean(value["alert"]) };
            }
            catch { return null; }
        }

        // Reveal when the page shows most of the text it had last time and has stopped
        // growing, or after it settles anywhere above a minimum, or after 15 seconds.
        private async void WatchReadiness()
        {
            int generation = ++readyGeneration;
            DateTime started = DateTime.UtcNow;
            string effective = EffectiveTheme(state.settings.theme);
            int target = ThemeSnapshotCompatible(snapshotMeta, effective) && snapshotMeta.textLen > 0 ? Math.Min(400, (int)(snapshotMeta.textLen * 0.6)) : 150;
            int lastNodes = -1, lastText = -1, stable = 0;
            Trace.Write("watch target=" + target + " theme=" + effective);
            while (generation == readyGeneration && !closing && !wbReady)
            {
                await Task.Delay(200);
                if (generation != readyGeneration || closing || wbReady) return;
                Probe probe = await ProbeAsync();
                double elapsed = (DateTime.UtcNow - started).TotalSeconds;
                if (generation != readyGeneration || closing || wbReady) return;
                if (probe != null)
                {
                    bool settled = lastNodes >= 0 && Math.Abs(probe.n - lastNodes) <= Math.Max(3, lastNodes / 50) &&
                        Math.Abs(probe.t - lastText) <= Math.Max(10, lastText / 50);
                    stable = settled ? stable + 1 : 0;
                    lastNodes = probe.n; lastText = probe.t;
                    if (SnapshotStore.ParseColor(probe.bg) != null) pageBg = probe.bg;
                    Trace.Write(String.Format("probe t={0} n={1} stable={2} bg={3}", probe.t, probe.n, stable, probe.bg));
                    Color? now = SnapshotStore.ParseColor(probe.bg);
                    bool themed = now.HasValue && IsDark(now.Value) == (EffectiveTheme(state.settings.theme) != "light");
                    // A real pairing form or error must stay usable. An actual editor
                    // may intentionally use its own light theme; never overwrite it.
                    if (probe.pairing || probe.alert || (probe.editor && stable >= 1) ||
                        (themed && ((probe.t >= target && stable >= 1) || (probe.t >= 80 && stable >= 6))))
                    {
                        lastProbeText = probe.t;
                        RevealWorkbench(probe.pairing ? "pairing-form" : probe.alert ? "page-alert" : "content");
                        return;
                    }
                }
                if (elapsed > 15) { RevealWorkbench("timeout"); return; }
            }
        }

        private static bool IsDark(Color c) { return (0.2126 * c.R + 0.7152 * c.G + 0.0722 * c.B) / 255.0 < 0.45; }

        private void RevealWorkbench(string reason)
        {
            if (wbReady || closing) return;
            Trace.Write("reveal " + reason);
            wbReady = true;
            ApplyWorkbenchLayout();
            EmitWorkbench();
            Task fresh = CaptureSoonAsync(2500); // a current picture for next time
        }

        // ---------- the last look of the workbench ----------

        private async Task CaptureSoonAsync(int delay)
        {
            await Task.Delay(delay);
            await CaptureSnapshotAsync(false);
        }

        // Overlay previews may show any current screen, but transient pairing or
        // error pages must never replace the reusable "last look" on disk.
        private async Task<bool> CanPersistWorkbenchSnapshotAsync()
        {
            int account = accountGeneration, document = readyGeneration;
            if (!wbReady || wbNavigating || closing || !SignedIn) return false;
            Probe probe = await ProbeAsync();
            if (account != accountGeneration || document != readyGeneration || !wbReady || wbNavigating || closing) return false;
            if (probe == null || probe.pairing || probe.alert || (!probe.editor && probe.t < 80) || SnapshotStore.ParseColor(probe.bg) == null) return false;
            pageBg = probe.bg;
            lastProbeText = probe.t;
            return true;
        }

        // Saves what the workbench shows right now. Only possible while it is visible.
        private async Task CaptureSnapshotAsync(bool force)
        {
            int generation = accountGeneration;
            int document = readyGeneration;
            string skin = EffectiveTheme(state.settings.theme);
            if (!SignedIn) return;
            CoreWebView2 core = workbench == null ? null : workbench.CoreWebView2;
            if (core == null || capturing || !wbLoaded || !wbReady || wbOverlay || !workbench.Visible || !Visible || WindowState == FormWindowState.Minimized)
            {
                if (core != null && wbLoaded) Trace.Write(String.Format("snapshot not now: capturing={0} ready={1} overlay={2} viewVisible={3} formVisible={4} state={5}",
                    capturing, wbReady, wbOverlay, workbench.Visible, Visible, WindowState));
                return;
            }
            if (!force && (DateTime.UtcNow - lastSnapshotAt).TotalSeconds < 5) return;
            capturing = true;
            try
            {
                if (!await CanPersistWorkbenchSnapshotAsync()) return;
                byte[] jpeg = await CapturePreviewBounded(core);
                if (jpeg == null) { Trace.Write("snapshot skipped (no frame)"); return; }
                RequireGeneration(generation);
                if (workbench == null || workbench.CoreWebView2 != core || document != readyGeneration ||
                    skin != EffectiveTheme(state.settings.theme) || !wbReady || wbNavigating) return;
                SaveSnapshot(jpeg);
            }
            catch (Exception failure) { Trace.Write("snapshot failed " + failure.GetType().Name); }
            finally { capturing = false; }
        }

        // A covered or minimized window stops painting, and a capture can then wait
        // indefinitely. Never wait more than 3 seconds for a frame.
        private static async Task<byte[]> CapturePreviewBounded(CoreWebView2 core)
        {
            MemoryStream stream = new MemoryStream();
            Task capture = core.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Jpeg, stream);
            if (await Task.WhenAny(capture, Task.Delay(3000)) != capture)
            {
                Task observed = capture.ContinueWith(delegate(Task late) { Exception ignored = late.Exception; stream.Dispose(); });
                return null;
            }
            using (stream)
            {
                await capture; // surfaces a capture error
                return stream.Length >= 2048 ? stream.ToArray() : null;
            }
        }

        private void SaveSnapshot(byte[] jpeg)
        {
            if (!SignedIn || SnapshotRoot == null || jpeg == null || jpeg.Length < 2048 || workbench == null) return;
            double dpr = wbLayout.dpr > 0.5 && wbLayout.dpr < 8 ? wbLayout.dpr : Native.DpiOf(Handle) / 96.0;
            SnapshotMeta meta = new SnapshotMeta { skin = EffectiveTheme(state.settings.theme), bg = pageBg, textLen = lastProbeText, width = workbench.Width, height = workbench.Height,
                dpr = dpr, savedAt = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() };
            string dir = SnapshotRoot;
            try { SnapshotStore.Save(dir, jpeg, meta); } catch { }
            snapshotMeta = meta;
            lastSnapshotAt = DateTime.UtcNow;
            Trace.Write("snapshot " + jpeg.Length + " bytes " + meta.width + "x" + meta.height + " text=" + meta.textLen);
            Emit("snapshot", new { savedAt = meta.savedAt });
        }

        private object SnapshotDto()
        {
            string effective = EffectiveTheme(state.settings.theme);
            Color canvas = ThemeCanvas(effective);
            string fallback = String.Format("rgb({0}, {1}, {2})", canvas.R, canvas.G, canvas.B);
            if (!SignedIn || SnapshotRoot == null) return new { image = "", bg = fallback, skin = effective, w = 0, h = 0, dpr = 1.0 };
            SnapshotMeta meta = SnapshotStore.LoadMeta(SnapshotRoot);
            if (!ThemeSnapshotCompatible(meta, effective)) return new { image = "", bg = fallback, skin = effective, w = 0, h = 0, dpr = 1.0 };
            byte[] jpeg = meta == null ? null : SnapshotStore.LoadImage(SnapshotRoot);
            if (jpeg == null) return new { image = "", bg = fallback, skin = effective, w = 0, h = 0, dpr = 1.0 };
            return new { image = "data:image/jpeg;base64," + Convert.ToBase64String(jpeg), bg = meta.bg ?? fallback, skin = meta.skin, w = meta.width, h = meta.height, dpr = meta.dpr };
        }

        private void SetWorkbenchLayout(Dictionary<string, object> args)
        {
            bool wasVisible = wbLayout.visible;
            wbLayout.visible = Bool(args, "visible");
            if (wbLayout.visible && !wasVisible && wbReady) { Task fresh = CaptureSoonAsync(3000); }
            if (wbLayout.visible) // keep the last known size while the page is not shown
            {
                wbLayout.x = Num(args, "x"); wbLayout.y = Num(args, "y");
                wbLayout.w = Num(args, "w"); wbLayout.h = Num(args, "h");
                wbLayout.dpr = Num(args, "dpr"); wbLayout.r = Num(args, "r");
            }
            ApplyWorkbenchLayout();
        }

        // Where the workbench sits. Before the page has reported its layout, estimate it
        // from the window size so a background load lays out at the real size.
        private Rectangle WorkbenchRect(double dpr)
        {
            if (wbLayout.w > 0 && wbLayout.h > 0)
                return new Rectangle(shell.Left + (int)Math.Round(wbLayout.x * dpr), shell.Top + (int)Math.Round(wbLayout.y * dpr),
                    (int)Math.Round(wbLayout.w * dpr), (int)Math.Round(wbLayout.h * dpr));
            int left = (int)Math.Round(77 * dpr), top = (int)Math.Round(110 * dpr);
            return new Rectangle(shell.Left + left, shell.Top + top,
                Math.Max(16, shell.Width - left - (int)Math.Round(13 * dpr)), Math.Max(16, shell.Height - top - (int)Math.Round(13 * dpr)));
        }

        // While the window is on screen and a page is loaded, the workbench view stays
        // alive at its real size: in front of the app page when it should be seen, behind
        // it otherwise. Behind, it keeps loading at full speed and can still be captured.
        private void ApplyWorkbenchLayout()
        {
            secondary?.RefreshLayout();
            if (workbench == null || workbench.IsDisposed) return;
            double dpr = wbLayout.dpr > 0.5 && wbLayout.dpr < 8 ? wbLayout.dpr : Native.DpiOf(Handle) / 96.0;
            Rectangle rect = WorkbenchRect(dpr);
            bool onScreen = Visible && WindowState != FormWindowState.Minimized && !closing;
            if (rect.Width >= 16 && rect.Height >= 16 && workbench.Bounds != rect) workbench.Bounds = rect;
            if (!onScreen || !wbLoaded)
            {
                if (workbench.Visible) workbench.Visible = false;
                return;
            }
            bool front = wbLayout.visible && !wbOverlay && wbReady && rect.Width >= 16 && rect.Height >= 16;
            // A dialog changes z-order, not the view's shape. Resetting Region
            // on every overlay tears down and recreates the native clip surface.
            int radius = Math.Max(0, (int)Math.Round(wbLayout.r * dpr));
            string key = rect.Width + "x" + rect.Height + "r" + radius;
            if (key != regionKey)
            {
                regionKey = key;
                Region old = workbench.Region;
                workbench.Region = radius > 0 ? BottomRounded(rect.Width, rect.Height, radius) : null;
                if (old != null) old.Dispose();
            }
            if (!workbench.Visible) workbench.Visible = true;
            if (front) { if (Controls.GetChildIndex(workbench) != 0) workbench.BringToFront(); }
            else
            {
                if (workbench.ContainsFocus) shell.Focus(); // never type into a view that is not shown
                if (Controls.GetChildIndex(workbench) < Controls.GetChildIndex(shell)) workbench.SendToBack();
            }
        }

        private static Region BottomRounded(int width, int height, int radius)
        {
            using (GraphicsPath path = new GraphicsPath())
            {
                int d = Math.Min(radius * 2, Math.Min(width, height));
                path.AddLine(0, 0, width, 0);
                path.AddArc(width - d, height - d, d, d, 0, 90);
                path.AddArc(0, height - d, d, d, 90, 90);
                path.CloseFigure();
                return new Region(path);
            }
        }

        // Native views always sit above the page, so page dialogs would be hidden
        // behind the workbench. While a dialog is open, show a still image instead.
        private async Task<object> SetOverlayAsync(bool on, bool prepare = false)
        {
            string preview = null;
            if (on && prepare && !wbOverlay && workbench != null && workbench.Visible && workbench.CoreWebView2 != null)
            {
                int account = accountGeneration;
                CoreWebView2 core = workbench.CoreWebView2;
                try
                {
                    byte[] jpeg = await CapturePreviewBounded(core);
                    if (account != accountGeneration || !SignedIn || workbench?.CoreWebView2 != core) return new { preview = "" };
                    if (jpeg != null && jpeg.Length < 12 * 1024 * 1024)
                    {
                        preview = "data:image/jpeg;base64," + Convert.ToBase64String(jpeg);
                        // Dialog previews are transient. Persistent snapshots
                        // use the separate content/readiness checks.
                    }
                    else Trace.Write("overlay preview skipped (no frame)");
                }
                catch (Exception failure) { Trace.Write("overlay preview failed " + failure.GetType().Name); }
            }
            if (prepare) return new { preview = preview };
            wbOverlay = on;
            ApplyWorkbenchLayout();
            return new { preview = preview };
        }
    }

    // Same-origin popups opened by the workbench (window.open). External
    // addresses go to the system browser instead.
    internal sealed class PopupForm : Form
    {
        private readonly LauncherConfig config;
        public WebView2 View { get; private set; }

        public PopupForm(LauncherConfig configuration, Icon icon)
        {
            config = configuration;
            Text = "云端工作室";
            Icon = icon;
            AutoScaleMode = AutoScaleMode.None;
            float scale = DeviceDpi / 96f;
            Size = new Size((int)(1100 * scale), (int)(760 * scale));
            StartPosition = FormStartPosition.CenterParent;
            View = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Color.White };
            Controls.Add(View);
        }

        public async Task InitializeAsync(CoreWebView2Environment environment, bool devMode)
        {
            await View.EnsureCoreWebView2Async(environment);
            CoreWebView2 core = View.CoreWebView2;
            core.Settings.AreDevToolsEnabled = devMode;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsWebMessageEnabled = false;
            core.Settings.IsStatusBarEnabled = false;
            core.NavigationStarting += (sender, e) =>
            {
                if (e.Uri == "about:blank" || config.IsSameOrigin(e.Uri)) return;
                e.Cancel = true;
                if (e.IsUserInitiated) MainForm.OpenExternal(e.Uri);
            };
            core.NewWindowRequested += (sender, e) =>
            {
                e.Handled = true;
                if (e.IsUserInitiated) MainForm.OpenExternal(e.Uri);
            };
            core.DocumentTitleChanged += delegate { Text = String.IsNullOrWhiteSpace(core.DocumentTitle) ? "云端工作室" : MainForm.Clean(core.DocumentTitle, 120); };
            core.WindowCloseRequested += delegate { Close(); };
        }
    }
}
