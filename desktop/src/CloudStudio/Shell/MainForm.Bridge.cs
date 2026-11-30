using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

namespace OrcaWorkbench
{
    // Page <-> native messages. The page sends {id, cmd, args}; native replies
    // {type:"reply", id, ok, data|error} and pushes {type:"event", name, data}.
    internal sealed partial class MainForm
    {
        private bool startupActionsDone;

        private async void OnShellMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (!e.Source.StartsWith("https://" + ShellHost + "/", StringComparison.OrdinalIgnoreCase)) return;
            Dictionary<string, object> message;
            try { message = Json.Read<Dictionary<string, object>>(e.WebMessageAsJson); }
            catch { return; }
            if (message == null) return;
            object idValue, cmdValue, argsValue;
            message.TryGetValue("id", out idValue);
            message.TryGetValue("cmd", out cmdValue);
            message.TryGetValue("args", out argsValue);
            string cmd = cmdValue as string;
            Dictionary<string, object> args = argsValue as Dictionary<string, object> ?? new Dictionary<string, object>();
            if (String.IsNullOrEmpty(cmd) || cmd.Length > 64) return;
            try
            {
                object data = await Dispatch(cmd, args);
                Reply(idValue, true, data, null);
            }
            catch (SafeFailure failure) { Reply(idValue, false, null, failure.Message); }
            catch (System.Net.Http.HttpRequestException failure) { Reply(idValue, false, null, NetworkPolicy.Explain(failure)); }
            catch (OperationCanceledException) { Reply(idValue, false, null, closing ? "程序正在退出。" : "操作超时，请稍后重试。"); }
            catch (Exception) { Reply(idValue, false, null, "操作未完成，请重试。"); }
        }

        private async Task<object> DispatchCore(string cmd, Dictionary<string, object> args)
        {
            switch (cmd)
            {
                // ----- app & window -----
                case "app.ready":
                    object snapshot = Snapshot();
                    BeginInvoke(new Action(AfterShellReady));
                    return snapshot;
                case "app.exit": BeginInvoke(new Action(RequestExit)); return null;
                case "app.showLegacy": return AppInstance.ShowLegacyWindow(config);
                case "app.openFolder": OpenFolder(Str(args, "which", 16)); return null;
                case "app.openT3Download":
                    RequireAccount();
                    if (!HasT3Workbench) throw new SafeFailure("此账号没有 T3 Code 工作室权限。");
                    string platform = Str(args, "platform", 16);
                    if (platform == "android") OpenExternal("https://play.google.com/store/apps/details?id=com.t3tools.t3code");
                    else if (platform == "ios") OpenExternal("https://apps.apple.com/app/id6787819824");
                    else throw new SafeFailure("请选择 Android 或 iPhone / iPad。");
                    return null;
                case "app.openMobileHelp":
                    if (!config.Ready) throw new SafeFailure(config.Problem);
                    OpenExternal(config.baseUrl + "/_access/mobile");
                    return null;
                case "window.drag": BeginDrag(); return null;
                case "window.resize": BeginResize(Str(args, "edge", 16)); return null;
                case "window.minimize": WindowState = FormWindowState.Minimized; return null;
                case "window.toggleMaximize": ToggleMaximize(); return null;
                case "window.close": await CaptureSnapshotAsync(true); BeginInvoke(new Action(CloseRequested)); return null;
                case "settings.set": return SetSetting(Str(args, "key", 32), Value(args, "value"));

                // ----- embedded workbench -----
                case "wb.open": return await OpenWorkbenchAsync(Bool(args, "reset"));
                case "wb.disconnect": return await DisconnectWorkbenchAsync();
                case "wb.reload": await WorkbenchCommand("reload"); return null;
                case "wb.back": await WorkbenchCommand("back"); return null;
                case "wb.forward": await WorkbenchCommand("forward"); return null;
                case "wb.home": await WorkbenchCommand("home"); return null;
                case "wb.devtools": await WorkbenchCommand("devtools"); return null;
                case "wb.snapshot": return SnapshotDto();
                case "wb.reveal": if (wbLoaded && !wbReady) RevealWorkbench("user"); return null;
                case "wb.layout": SetWorkbenchLayout(args); return null;
                case "wb.overlay": return await SetOverlayAsync(Bool(args, "on"), Bool(args, "prepare"));

                // ----- local tools -----
                case "local.status": return await LocalStatusAsync();
                case "local.register": return await RegisterDeviceAsync(Str(args, "name", 200));
                case "local.totpSetup": return await TotpSetupAsync();
                case "local.totpConfirm": return await TotpConfirmAsync(Str(args, "code", 16));
                case "local.authMode": return await SetAuthModeAsync(Str(args, "mode", 16));
                case "local.localAccess": return await SetLocalAccessAsync(Bool(args, "enabled"));
                case "local.connect": return await LocalPerformAsync("connect", null, "正在连接本机工具，授权将按所选方式进行。");
                case "local.disconnect": return await LocalPerformAsync("disconnect", null, "已断开本机工具，并关闭本机快捷放行。");
                case "local.stopTasks": return await LocalPerformAsync("stop_tasks", null, "已停止这台电脑上的本机任务，桌面操作也已关闭。");
                case "local.resetControl": return await LocalPerformAsync("reset_control", null, "已结束配对并关闭快捷放行，通道仍保持连接。");
                case "local.desktop":
                    bool enabled = Bool(args, "enabled");
                    return await LocalPerformAsync("desktop", new { enabled = enabled }, enabled ? "已允许桌面操作（屏幕、鼠标和键盘）。" : "已关闭桌面操作。");
                case "local.setWorkspace": return await SetWorkspaceAsync(Str(args, "path", 1024));
                case "local.pickWorkspace": return PickWorkspace(Str(args, "current", 1024));

                // ----- phone -----
                case "mobile.generate": return await GenerateMobileAsync();
                case "mobile.copy": return CopyPairing();

                // ----- server status panel, account profile & management -----
                case "server.status": return await ServerStatusAsync(Str(args, "history", 8), Num(args, "since"));
                case "account.profile": return await AccountProfileAsync();
                case "account.saveProfile": return await SaveAccountProfileAsync(args);
                case "account.changePassword": return await AccountManagementAsync("changePassword", args);
                case "accounts.list": return await AccountManagementAsync("list", args);
                case "accounts.create": return await AccountManagementAsync("create", args);
                case "accounts.update": return await AccountManagementAsync("update", args);
                case "accounts.resetPassword": return await AccountManagementAsync("resetPassword", args);
                case "accounts.revokeSessions": return await AccountManagementAsync("revokeSessions", args);
                case "accounts.delete": return await AccountManagementAsync("delete", args);
                case "accounts.createInvite": return await AccountManagementAsync("createInvite", args);
                case "accounts.revokeInvite": return await AccountManagementAsync("revokeInvite", args);
                case "instance.inventory":
                    if (args.Count != 0) throw new SafeFailure("实例清单不接受额外参数。");
                    return await InstanceInventoryAsync();
                case "instance.creation": return await InstanceCreationAsync(args);

                // ----- updates -----
                case "update.check": await updates.CheckAsync(EmitUpdate); return updates.Snapshot();
                case "update.download": await updates.DownloadAsync(EmitUpdate); return updates.Snapshot();
                case "update.restart":
                    if (!updates.ReadyToApply) throw new SafeFailure("新版本还没有下载完成。");
                    applyUpdateOnExit = true;
                    BeginInvoke(new Action(RequestExit));
                    return null;
            }
            throw new SafeFailure("不支持的操作。");
        }

        private void Reply(object id, bool ok, object data, string error)
        {
            if (id == null) return;
            PostToShell(new { type = "reply", id = id, ok = ok, data = data, error = error ?? "" });
        }

        internal void Emit(string name, object data) { PostToShell(new { type = "event", name = name, data = data }); }

        private void EmitSafe(string name, object data) { try { Emit(name, data); } catch { } }

        private void PostToShell(object payload)
        {
            if (IsDisposed) return;
            if (InvokeRequired) { try { BeginInvoke(new Action(() => PostToShell(payload))); } catch { } return; }
            try { if (shell.CoreWebView2 != null) shell.CoreWebView2.PostWebMessageAsJson(Json.Write(payload)); }
            catch { }
        }

        private object Snapshot()
        {
            return new
            {
                app = new
                {
                    version = updates.CurrentVersion,
                    buildId = config.buildId ?? "",
                    configured = config.Ready,
                    problem = config.Problem ?? "",
                    host = config.HostLabel,
                    canRegister = HasRegistrationKey,
                    machine = Clean(Environment.MachineName, 80),
                    devMode = devMode,
                    dataRoot = AppPaths.DataRoot,
                    backendRoot = backend == null ? "" : backend.Root
                },
                account = AccountDto(),
                workbenches = WorkbenchesDto(),
                secondary = secondary == null ? null : new { workbench = secondary.WebDto(), runtime = secondary.RuntimeDto() },
                settings = SettingsDto(),
                window = WindowDto(),
                runtime = RuntimeDto(),
                workbench = WorkbenchDto(),
                legacy = LegacyDto(),
                update = updates.Snapshot()
            };
        }

        private void AfterShellReady()
        {
            Reveal();
            if (publicConfig.AccountLogin) Observe(RestoreAccountAsync());
        }

        private static void Observe(Task task)
        {
            task.ContinueWith(delegate(Task failed) { Exception ignored = failed.Exception; }, TaskContinuationOptions.OnlyOnFaulted);
        }

        private object SettingsDto()
        {
            AppSettings s = state.settings;
            return new
            {
                closeAction = s.closeAction,
                autoOpenWorkbench = s.autoOpenWorkbench,
                preloadWorkbench = s.PreloadEnabled,
                autoConnectLocal = s.autoConnectLocal,
                startWithWindows = s.startWithWindows,
                autoCheckUpdates = s.autoCheckUpdates,
                sidebarCollapsed = s.sidebarCollapsed,
                theme = s.theme ?? "light"
            };
        }

        private object SetSetting(string key, object value)
        {
            AppSettings s = state.settings;
            switch (key)
            {
                case "closeAction":
                    string action = value as string;
                    if (action != "tray" && action != "exit") throw new SafeFailure("设置值不正确。");
                    s.closeAction = action; break;
                case "autoOpenWorkbench": s.autoOpenWorkbench = AsBool(value); break;
                case "preloadWorkbench": s.preloadWorkbench = AsBool(value); break;
                case "autoConnectLocal": s.autoConnectLocal = AsBool(value); break;
                case "autoCheckUpdates": s.autoCheckUpdates = AsBool(value); break;
                case "sidebarCollapsed": s.sidebarCollapsed = AsBool(value); break;
                case "theme":
                    string theme = value as string;
                    if (Array.IndexOf(AppSettings.Themes, theme) < 0) throw new SafeFailure("设置值不正确。");
                    s.theme = theme; ApplyTheme(); break;
                case "startWithWindows":
                    bool start = AsBool(value);
                    try { AutoStart.Apply(start); }
                    catch { throw new SafeFailure("无法修改开机启动设置，请检查当前账户权限。"); }
                    s.startWithWindows = start; break;
                default: throw new SafeFailure("未知设置项。");
            }
            try { store.Save(state); }
            catch { throw new SafeFailure("设置未能保存，请确认磁盘空间后重试。"); }
            return SettingsDto();
        }

        private object WindowDto()
        {
            return new { maximized = WindowState == FormWindowState.Maximized, active = Form.ActiveForm == this };
        }

        private string lastWindowJson;
        private void EmitWindow()
        {
            if (closing) return;
            object dto = WindowDto();
            string json = Json.Write(dto);
            if (json == lastWindowJson) return;
            lastWindowJson = json;
            Emit("window", dto);
        }

        private void OpenFolder(string which)
        {
            string path = which == "data" ? AppPaths.DataRoot :
                which == "backend" ? (backend == null ? null : backend.Root) :
                which == "workspace" ? lastWorkspace : null;
            if (String.IsNullOrEmpty(path) || !Directory.Exists(path)) throw new SafeFailure("这个文件夹还不存在。");
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("explorer.exe", "\"" + path + "\"") { UseShellExecute = true }); }
            catch { throw new SafeFailure("无法打开资源管理器。"); }
        }

        // ----- argument helpers -----

        private static object Value(Dictionary<string, object> args, string key)
        {
            object value;
            return args.TryGetValue(key, out value) ? value : null;
        }
        private static string Str(Dictionary<string, object> args, string key, int max)
        {
            string text = Value(args, key) as string;
            if (text == null) return "";
            if (text.Length > max || LauncherConfig.ContainsControl(text)) throw new SafeFailure("输入内容过长或包含无效字符。");
            return text;
        }
        private static bool Bool(Dictionary<string, object> args, string key) { return AsBool(Value(args, key)); }
        private static bool AsBool(object value)
        {
            if (value is bool) return (bool)value;
            if (value == null) return false;
            throw new SafeFailure("设置值不正确。");
        }
        private static double Num(Dictionary<string, object> args, string key)
        {
            object value = Value(args, key);
            if (value is int) return (int)value;
            if (value is long) return (long)value;
            if (value is decimal) return (double)(decimal)value;
            if (value is double) return (double)value;
            return 0;
        }

        internal static string Clean(string text, int limit)
        {
            if (text == null) return "";
            text = text.Replace('\r', ' ').Replace('\n', ' ').Replace('\t', ' ');
            return text.Length > limit ? text.Substring(0, limit) + "…" : text;
        }

        internal static IEnumerable<object> Items(object value)
        {
            if (value == null || value is string) yield break;
            IEnumerable items = value as IEnumerable;
            if (items == null || value is IDictionary) yield break;
            foreach (object item in items) yield return item;
        }
    }
}
