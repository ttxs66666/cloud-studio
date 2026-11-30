using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;

namespace OrcaWorkbench
{
    internal sealed partial class MainForm
    {
        private TenantAuthClient tenantAuth;
        private TenantSessionStore rememberedSession;
        private TenantReply accountSession;
        private TenantScope tenantScope;
        private string tenantBrowserRoot;
        private bool orcaBrowserNeedsPair;
        private CoreWebView2Environment tenantEnvironment;
        private readonly SemaphoreSlim accountGate = new SemaphoreSlim(1, 1);
        private readonly SemaphoreSlim sessionGate = new SemaphoreSlim(1, 1);
        private CancellationTokenSource sessionLifetime = new CancellationTokenSource();
        private bool accountBusy, accountRestoring, accountInitialized, rememberAccount;
        private int accountGeneration;
        private readonly TenantRefreshSchedule accessRefresh = new TenantRefreshSchedule();
        private string accountError = "";
        private readonly List<PopupForm> accountPopups = new List<PopupForm>();
        private string SnapshotRoot { get { return tenantScope == null ? null : tenantScope.Root; } }
        private bool SignedIn { get { return accountSession != null && !accountBusy && config.Ready && !closing; } }
        private bool UsesLegacyDeviceScope { get { return accountSession != null && accountSession.profile.legacyDeviceScope; } }
        private bool LegacyIsRunning { get { return UsesLegacyDeviceScope && AppInstance.LegacyRunning(config); } }

        private void InitializeAccountLogin()
        {
            if (tenantAuth != null) { tenantAuth.Dispose(); tenantAuth = null; }
            if (!publicConfig.AccountLogin) { rememberedSession = null; accountRestoring = false; return; }
            tenantAuth = new TenantAuthClient(publicConfig.authOrigin);
            rememberedSession = new TenantSessionStore(AppPaths.DataRoot, publicConfig.authOrigin, state.installationId);
            accountRestoring = rememberedSession.Load() != null;
        }
        private object AccountDto()
        {
            TenantProfile profile = accountSession == null ? null : accountSession.profile;
            return new {
                signedIn = SignedIn, busy = accountBusy || accountRestoring,
                configured = tenantAuth != null, error = accountError,
                serverUrl = publicConfig?.authOrigin ?? "",
                serverEditable = publicConfig == null || !publicConfig.Embedded,
                canViewInstanceInventory = SignedIn && profile != null && profile.canViewInstanceInventory,
                canManageAccounts = SignedIn && profile != null && profile.canManageAccounts,
                canCreateIsolatedInstance = SignedIn && profile != null && (profile.canCreateIsolatedInstance || profile.canManageAccounts),
                username = profile == null ? "" : Clean(profile.username, 80),
                role = profile == null ? "" : Clean(profile.role, 32),
                displayName = profile == null ? "" : Clean(profile.displayName, 80),
                instanceId = profile == null ? "" : Clean(profile.instanceId, 80), remember = rememberAccount
            };
        }
        private void EmitAccount() { Emit("account", new { account = AccountDto(), snapshot = Snapshot() }); }
        private void RequireAccount()
        { if (!SignedIn) throw new SafeFailure("请先登录云端工作室账号。"); }
        private void RequireGeneration(int generation)
        { if (generation != accountGeneration || !SignedIn) throw new SafeFailure("账号已切换，请重新操作。"); }
        private bool AccountCommand(string cmd)
        {
            return cmd.StartsWith("wb.", StringComparison.Ordinal) || cmd.StartsWith("local.", StringComparison.Ordinal) ||
                cmd.StartsWith("mobile.", StringComparison.Ordinal) || cmd.StartsWith("accounts.", StringComparison.Ordinal) ||
                cmd == "app.showLegacy" || cmd == "app.openMobileHelp" || cmd == "app.openFolder" ||
                cmd == "account.profile" || cmd == "account.saveProfile" || cmd == "account.changePassword" ||
                cmd == "instance.inventory" || cmd == "instance.creation";
        }
        private async Task<object> Dispatch(string cmd, Dictionary<string, object> args)
        {
            if (cmd == "account.setServerUrl") return SetServerUrl(Str(args, "serverUrl", 256));
            if (cmd == "account.login") return await LoginAccountAsync(Str(args, "username", 128), Str(args, "password", 1024), Bool(args, "remember"));
            if (cmd == "account.register") return await RegisterAccountAsync(Str(args, "inviteCode", 256), Str(args, "username", 128), Str(args, "displayName", 128), Str(args, "password", 1024), Bool(args, "remember"));
            if (cmd == "account.logout") { await LogoutAccountAsync(true); return null; }
            if (!AccountCommand(cmd)) return await DispatchCore(cmd, args);
            RequireAccount();
            int generation = accountGeneration;
            bool expired = false;
            try
            {
                await sessionGate.WaitAsync();
                try
                {
                    RequireGeneration(generation);
                    if (cmd == "wb.open" || cmd == "local.connect" || cmd == "local.register" || cmd == "mobile.generate" ||
                        cmd == "account.saveProfile" || cmd == "instance.inventory" || cmd == "accounts.list")
                        await RefreshAccountAsync();
                    RequireGeneration(generation);
                }
                finally { sessionGate.Release(); }
                string workbenchId = Str(args, "workbenchId", 16);
                if (workbenchId != "" && workbenchId != "orca" && workbenchId != "t3") throw new SafeFailure("未知工作室。");
                if (workbenchId == "" && !accountSession.profile.HasOrca && HasT3Workbench &&
                    (cmd.StartsWith("wb.", StringComparison.Ordinal) || cmd.StartsWith("local.", StringComparison.Ordinal) ||
                     cmd.StartsWith("mobile.", StringComparison.Ordinal) || cmd == "app.openFolder"))
                    workbenchId = "t3";
                if (workbenchId == "t3" && !HasT3Workbench) throw new SafeFailure("此账号没有 T3 Code 工作室权限。");
                if (cmd == "wb.layout" && Bool(args, "visible"))
                {
                    if (workbenchId == "t3") { wbLayout.visible = false; ApplyWorkbenchLayout(); }
                    if (workbenchId != "t3") secondary?.HideForeground();
                }
                object result = workbenchId == "t3" ? await DispatchSecondary(workbenchId, cmd, args) : await DispatchCore(cmd, args);
                RequireGeneration(generation);
                return result;
            }
            catch (TenantSessionExpired) { expired = true; }
            if (expired) await LogoutAccountAsync(false);
            throw new SafeFailure("登录已失效，请重新登录。");
        }

        private object SetServerUrl(string rawUrl)
        {
            if (SignedIn || accountBusy || accountRestoring) throw new SafeFailure("请先退出当前账号再修改服务器地址。");
            if (publicConfig != null && publicConfig.Embedded) throw new SafeFailure("此版本已固定服务器地址。");
            string normalized = LauncherConfig.NormalizeOrigin(rawUrl);
            if (String.IsNullOrEmpty(normalized)) throw new SafeFailure("请输入有效的 HTTPS 服务器地址，例如 https://studio.example.com");
            state.settings.serverUrl = normalized;
            try { store.Save(state); } catch { }
            publicConfig = LauncherConfig.Public(normalized, "community", false);
            config = publicConfig;
            InitializeAccountLogin();
            accountError = "";
            EmitAccount();
            return AccountDto();
        }

        private async Task<object> RegisterAccountAsync(string inviteCode, string username, string displayName, string password, bool remember)
        {
            if (tenantAuth == null) throw new SafeFailure("请先配置云端工作室服务器地址。");
            if (accountBusy || accountRestoring || SignedIn) throw new SafeFailure("正在处理账号操作，请稍候。");
            if (String.IsNullOrWhiteSpace(inviteCode) || String.IsNullOrWhiteSpace(username) ||
                String.IsNullOrWhiteSpace(displayName) || String.IsNullOrEmpty(password))
                throw new SafeFailure("请完整填写邀请码、用户名、显示名称与密码。");
            await accountGate.WaitAsync(); accountBusy = true; accountError = ""; EmitAccount();
            TenantReply reply = null;
            try
            {
                reply = await tenantAuth.RegisterWithInvite(inviteCode.Trim(), username.Trim(), displayName.Trim(), password, state.installationId, lifetime.Token);
                await AttachAccountAsync(reply, remember, null);
            }
            catch
            {
                if (reply != null) { Task revoked = tenantAuth.Logout(reply.sessionToken, state.installationId); }
                throw;
            }
            finally { password = null; accountBusy = false; accountGate.Release(); EmitAccount(); }
            StartAccountActions(); return AccountDto();
        }

        private async Task RestoreAccountAsync()
        {
            if (accountInitialized) return;
            accountInitialized = true;
            if (rememberedSession == null) return;
            RememberedAccount saved = rememberedSession.Load();
            if (saved == null) { accountRestoring = false; EmitAccount(); return; }
            await accountGate.WaitAsync(); accountBusy = true; EmitAccount();
            try
            {
                TenantReply reply = await tenantAuth.Session(saved.SessionToken, state.installationId, lifetime.Token);
                await AttachAccountAsync(reply, true, saved);
                accountError = "";
            }
            catch (TenantSessionExpired) { rememberedSession.Clear(); accountError = "登录已失效，请重新登录。"; }
            catch (Exception) { accountError = "暂时无法恢复登录，请检查网络后重新登录。"; }
            finally { accountBusy = false; accountRestoring = false; accountGate.Release(); EmitAccount(); }
            if (SignedIn) StartAccountActions();
        }
        private async Task<object> LoginAccountAsync(string username, string password, bool remember)
        {
            if (tenantAuth == null) throw new SafeFailure("登录服务未配置，请联系提供者。");
            if (accountBusy || accountRestoring || SignedIn) throw new SafeFailure("正在处理登录，请稍候。");
            if (String.IsNullOrWhiteSpace(username) || String.IsNullOrEmpty(password)) throw new SafeFailure("请输入账号和密码。");
            await accountGate.WaitAsync(); accountBusy = true; accountError = ""; EmitAccount();
            TenantReply reply = null;
            try
            {
                reply = await tenantAuth.Login(username.Trim(), password, state.installationId, lifetime.Token);
                await AttachAccountAsync(reply, remember, null);
            }
            catch
            {
                if (reply != null) { Task revoked = tenantAuth.Logout(reply.sessionToken, state.installationId); }
                throw;
            }
            finally { password = null; accountBusy = false; accountGate.Release(); EmitAccount(); }
            StartAccountActions(); return AccountDto();
        }
        private async Task AttachAccountAsync(TenantReply reply, bool remember, RememberedAccount restored)
        {
            reply.Validate();
            await sessionGate.WaitAsync();
            try
            {
                if (closing) throw new SafeFailure("程序正在退出。");
                LauncherConfig nextConfig = reply.profile.Configuration();
                TenantScope nextScope = new TenantScope(reply.profile, AppPaths.DataRoot, state.installationId);
                string browserRoot = nextScope.SelectOrcaBrowser(restored);
                if (remember) rememberedSession.Save(reply.sessionToken, Path.GetFileName(browserRoot));
                else rememberedSession.Clear();
                LaunchApi nextApi = new LaunchApi(nextConfig);
                RuntimeSession nextRuntime = new RuntimeSession(nextApi, nextScope.InstallationId);
                LocalBackend nextBackend = new LocalBackend(nextConfig.baseUrl, nextScope.BackendRoot, reply.profile.HasT3);
                config = nextConfig; tenantScope = nextScope;
                rememberAccount = remember;
                tenantBrowserRoot = browserRoot;
                orcaBrowserNeedsPair = !TenantScope.HasOrcaBrowserData(browserRoot);
                accountSession = reply; accountGeneration++;
                accessRefresh.Reset();
                sessionLifetime.Dispose(); sessionLifetime = new CancellationTokenSource();
                api = nextApi; runtime = nextRuntime; backend = nextBackend;
                secondary = reply.profile.HasT3 ? new SecondaryWorkbenchContext(this, reply.profile, sessionLifetime.Token) : null;
                snapshotMeta = SnapshotStore.LoadMeta(SnapshotRoot);
                startupActionsDone = false; lastLocal = null; lastWorkspace = null; localBusy = false;
                legacyRunning = serviceBusy = legacyChecked = false;
                runtimeTimer.Start();
            }
            finally { sessionGate.Release(); }
        }
        private async Task RefreshAccountAsync()
        {
            RequireAccount();
            int generation = accountGeneration;
            TenantReply previous = accountSession;
            CancellationToken cancellation = sessionLifetime.Token;
            accessRefresh.Attempted();
            TenantReply reply = await TenantRefresh.FetchCurrent(previous,
                () => tenantAuth.Session(previous.sessionToken, state.installationId, cancellation,
                    previous.profile, tenantScope.BackendRoot),
                () => generation == accountGeneration && SignedIn, cancellation);
            RequireGeneration(generation);
            if (rememberAccount) rememberedSession.Save(reply.sessionToken, Path.GetFileName(tenantBrowserRoot));
            config.invite = reply.profile.accessToken; config.deviceRegistrationKey = reply.profile.accessToken;
            accountSession = reply;
            secondary?.Refresh(reply.profile);
            if (previous.profile.canViewInstanceInventory != reply.profile.canViewInstanceInventory ||
                previous.profile.canManageAccounts != reply.profile.canManageAccounts ||
                previous.profile.canCreateIsolatedInstance != reply.profile.canCreateIsolatedInstance)
            {
                instanceCreationGeneration = -1;
                EmitAccount();
            }
        }
        private async Task<bool> RefreshExpiringAccessAsync()
        {
            if (!SignedIn) return false;
            int generation = accountGeneration;
            if (accessRefresh.Evaluate(accountSession) == TenantRefreshDecision.Skip) return true;
            // Do not delay normal lease heartbeats behind a local operation.
            // The ten-minute window leaves subsequent timer ticks time to retry.
            if (!await sessionGate.WaitAsync(0)) return generation == accountGeneration && SignedIn;
            bool expired = false;
            try
            {
                RequireGeneration(generation);
                TenantRefreshDecision decision = accessRefresh.Evaluate(accountSession);
                if (decision == TenantRefreshDecision.SessionExpired) expired = true;
                else if (decision == TenantRefreshDecision.RefreshAccess) await RefreshAccountAsync();
            }
            catch (TenantSessionExpired) { expired = true; }
            // A transient network/storage error preserves the runtime and local
            // backend. Attempted() bounds background retries to once a minute.
            catch { }
            finally { sessionGate.Release(); }
            if (expired && generation == accountGeneration && SignedIn) await LogoutAccountAsync(false);
            return generation == accountGeneration && SignedIn;
        }
        private void StartAccountActions()
        {
            if (!SignedIn || startupActionsDone) return;
            startupActionsDone = true;
            if (state.settings.autoOpenWorkbench)
            {
                string defaultWb = accountSession.profile.HasOrca ? "orca" : "t3";
                Emit("navigate", new { page = "workbench" });
                Observe(Dispatch("wb.open", new Dictionary<string, object> { ["workbenchId"] = defaultWb }));
            }
            else
            {
                if (accountSession.profile.CanReportInventoryRelayBindings()) Observe(RefreshInventoryAfterSignInAsync());
                if (state.settings.PreloadEnabled && accountSession.profile.HasOrca) Observe(PreloadAccountWorkbenchAsync());
            }
            if (state.settings.autoConnectLocal) Observe(AutoConnectLocalAsync());
        }
        private async Task RefreshInventoryAfterSignInAsync()
        {
            int generation = accountGeneration;
            await sessionGate.WaitAsync();
            try { RequireGeneration(generation); await RefreshAccountAsync(); }
            finally { sessionGate.Release(); }
        }
        private async Task PreloadAccountWorkbenchAsync()
        {
            int generation = accountGeneration; await sessionGate.WaitAsync();
            try { RequireGeneration(generation); await OpenWorkbenchAsync(false, true); }
            finally { sessionGate.Release(); }
        }
        private async Task LogoutAccountAsync(bool revoke)
        {
            await accountGate.WaitAsync();
            TenantReply previous = accountSession;
            Task cloudStop = Task.FromResult(0);
            accountBusy = true; accountGeneration++; accountError = "";
            accessRefresh.Reset();
            try
            {
                // Invalidate before awaiting anything. Owned backend disposal releases
                // its job and stops its children; other programs are never touched.
                try { rememberedSession?.Clear(); } catch { accountError = "本机登录记录未能清除，请关闭程序后重试。"; }
                sessionLifetime.Cancel(); runtimeTimer.Stop();
                if (runtime != null) { runtime.BeginClosing(); cloudStop = runtime.DisconnectAsync(); }
                if (backend != null) backend.Dispose();
                if (secondary != null) { await secondary.CloseAsync(); secondary = null; }
                UnloadWorkbench();
                foreach (PopupForm popup in accountPopups.ToArray()) { try { popup.Close(); popup.Dispose(); } catch { } }
                accountPopups.Clear();
                EmitAccount();
                await sessionGate.WaitAsync();
                try
                {
                    UnloadWorkbench();
                    try { await cloudStop; } catch { }
                    if (runtime != null) runtime.Dispose();
                    if (workbench != null)
                    {
                        try
                        {
                            if (workbench.CoreWebView2 != null)
                                await Task.WhenAny(workbench.CoreWebView2.Profile.ClearBrowsingDataAsync(), Task.Delay(5000));
                        }
                        catch { }
                        Controls.Remove(workbench); workbench.Dispose(); workbench = null;
                    }
                    workbenchInit = null; workbenchConfigured = false; tenantEnvironment = null;
                    if (api != null) api.Dispose(); api = null; runtime = null; backend = null;
                    if (SnapshotRoot != null) SnapshotStore.Clear(SnapshotRoot);
                    // Remove the old global preview too: it cannot be shown before login.
                    SnapshotStore.Clear(AppPaths.DataRoot);
                    snapshotMeta = null; lastSnapshotAt = DateTime.MinValue; pageBg = ""; lastProbeText = 0;
                    wbError = wbNotice = ""; wbBusy = wbOverlay = wbNavigating = false; capturing = false;
                    wbLayout.visible = false; lastRuntimeJson = lastWorkbenchJson = null;
                    ClearPairing(true); mobileBusy = false;
                    lastLocal = null; lastWorkspace = null; localBusy = false;
                    legacyRunning = serviceBusy = legacyChecked = false; lastLegacyJson = null;
                    startupActionsDone = false; rememberAccount = false;
                    accountSession = null; tenantScope = null; tenantBrowserRoot = null; config = publicConfig;
                }
                finally { sessionGate.Release(); }
                if (revoke && previous != null) await tenantAuth.Logout(previous.sessionToken, state.installationId);
                if (!revoke) accountError = "登录已失效，请重新登录。";
            }
            finally { accountBusy = false; accountGate.Release(); EmitAccount(); }
        }
    }
}
