using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace OrcaWorkbench
{
    // Local tools (the packaged service that lets the cloud assistant use this
    // PC, gated by the phone authenticator) and phone pairing.
    internal sealed partial class MainForm
    {
        private bool localBusy, legacyRunning, serviceBusy, legacyChecked;
        private object lastLocal;
        private string lastWorkspace;
        private string lastLegacyJson;
        private readonly CancellationTokenSource lifetime = new CancellationTokenSource();

        private bool HasRegistrationKey
        {
            get
            {
                string key = config.deviceRegistrationKey;
                return !String.IsNullOrWhiteSpace(key) && key.Length <= 8192 && !LauncherConfig.ContainsControl(key);
            }
        }

        private const string LegacyText = "旧版启动器还在运行，本机工具暂时由它使用。请在旧版窗口或托盘菜单中选择“退出并断开”，这里会自动接管。";
        private const string ServiceBusyText = "本机工具正在被另一个窗口使用。关闭那个窗口后，这里会自动接管。";

        private object LegacyDto() { return new { running = legacyRunning, serviceBusy = serviceBusy }; }

        private void Housekeeping()
        {
            if (closing) return;
            if (SignedIn)
            {
                bool legacy = LegacyIsRunning;
                bool busy = backend != null && backend.ServiceHeldElsewhere;
                bool wasBlocked = legacyRunning || serviceBusy;
                legacyRunning = legacy; serviceBusy = busy;
                string json = Json.Write(LegacyDto());
                if (json != lastLegacyJson)
                {
                    lastLegacyJson = json;
                    Emit("legacy", LegacyDto());
                    if (legacyChecked && wasBlocked && !legacy && !busy && state.settings.autoConnectLocal) { Task connecting = AutoConnectLocalAsync(); }
                }
                legacyChecked = true;
            }
            if (mobileExpiresAt.HasValue && mobileExpiresAt.Value <= DateTimeOffset.UtcNow) ClearPairing(true);
            if (updates.Enabled && state.settings.autoCheckUpdates && DateTime.UtcNow >= nextUpdateCheck)
            {
                nextUpdateCheck = DateTime.UtcNow.AddHours(6);
                Task checking = updates.CheckAsync(EmitUpdate);
            }
        }

        private void EmitUpdate()
        {
            if (InvokeRequired) { try { BeginInvoke(new Action(EmitUpdate)); } catch { } return; }
            Emit("update", updates.Snapshot());
        }

        // ---------- status ----------

        private object Blocked(string reason, string message)
        {
            return new { blocked = true, reason = reason, message = message ?? "", busy = localBusy };
        }

        private async Task<object> LocalStatusAsync()
        {
            if (!SignedIn || backend == null) return Blocked("unconfigured", "请先登录工作台账号。");
            if (!backend.Started)
            {
                if (legacyRunning || LegacyIsRunning) { legacyRunning = true; return Blocked("legacy", LegacyText); }
                if (backend.ServiceHeldElsewhere) { serviceBusy = true; return Blocked("busy", ServiceBusyText); }
            }
            if (localBusy && lastLocal != null) return lastLocal;
            try { return await ReadLocalStatus(); }
            catch (SafeFailure failure)
            {
                if (localBusy && lastLocal != null) return lastLocal;
                return Blocked("error", failure.Message);
            }
        }

        private async Task<object> ReadLocalStatus()
        {
            BackendStatus status = Json.Read<BackendStatus>(await backend.Call("status"));
            if (status == null) throw new SafeFailure("本机工具状态暂不可用。");
            lastWorkspace = status.workspace;
            lastLocal = LocalDto(status);
            return lastLocal;
        }

        private object LocalDto(BackendStatus s, bool? channelBusy = null)
        {
            return new
            {
                blocked = false,
                reason = "",
                busy = channelBusy ?? localBusy,
                state = s.state ?? "stopped",
                paired = s.paired,
                deviceId = Clean(s.device_id, 100),
                deviceName = Clean(s.device_name, 80),
                totp = s.totp_configured,
                authMode = LocalBackend.AuthMode(s),
                authenticationEnabled = s.authentication_enabled ?? (LocalBackend.AuthMode(s) != "off"),
                localAccessEnabled = s.local_access_enabled,
                controlPaused = s.control_paused,
                authorizationSource = s.authorization_source == "totp" || s.authorization_source == "local" || s.authorization_source == "off" ? s.authorization_source : "",
                control = s.control_state ?? "unconfigured",
                agent = Clean(s.control_agent, 120),
                workspace = Clean(s.workspace, 1024),
                desktop = s.desktop_enabled,
                desktopBusyChannel = s.desktop_busy_channel == "orca" || s.desktop_busy_channel == "t3" ? s.desktop_busy_channel : "",
                error = String.IsNullOrEmpty(s.error) ? "" : LocalBackend.SafeServiceMessage(s.error),
                activities = Activities(s.activities, 20),
                recent = Activities(s.recent, 40),
                tasks = Tasks(s.tasks, 20)
            };
        }

        private static List<object> Activities(object value, int limit)
        {
            List<object> result = new List<object>();
            foreach (object item in Items(value))
            {
                IDictionary<string, object> record = item as IDictionary<string, object>;
                if (record == null) continue;
                result.Add(new
                {
                    id = Clean(Field(record, "id"), 40),
                    agent = Clean(Field(record, "agent"), 60),
                    project = Clean(Field(record, "project"), 80),
                    method = Clean(Field(record, "method"), 40),
                    path = Clean(Field(record, "path"), 300),
                    status = Clean(Field(record, "status"), 20),
                    startedAt = Seconds(record, "started_at"),
                    at = Seconds(record, "at")
                });
            }
            if (result.Count > limit) result = result.GetRange(result.Count - limit, limit);
            result.Reverse(); // newest first
            return result;
        }

        private static List<object> Tasks(object value, int limit)
        {
            List<object> result = new List<object>();
            object list = value;
            IDictionary<string, object> wrapper = value as IDictionary<string, object>;
            if (wrapper != null && wrapper.ContainsKey("tasks")) list = wrapper["tasks"];
            foreach (object item in Items(list))
            {
                IDictionary<string, object> record = item as IDictionary<string, object>;
                if (record == null) continue;
                result.Add(new
                {
                    id = Clean(Field(record, "task_id"), 40),
                    status = Clean(Field(record, "status"), 20),
                    kind = Clean(Field(record, "kind"), 30),
                    program = Clean(Field(record, "program") ?? Field(record, "command"), 200),
                    agent = Clean(Field(record, "agent"), 60),
                    project = Clean(Field(record, "project"), 80),
                    startedAt = Seconds(record, "started_at")
                });
                if (result.Count >= limit) break;
            }
            return result;
        }

        private static string Field(IDictionary<string, object> record, string key)
        {
            object value;
            if (!record.TryGetValue(key, out value) || value == null) return null;
            return value as string ?? Convert.ToString(value, System.Globalization.CultureInfo.InvariantCulture);
        }

        private static long Seconds(IDictionary<string, object> record, string key)
        {
            object value;
            if (!record.TryGetValue(key, out value) || value == null) return 0;
            try { return (long)Math.Round(Convert.ToDouble(value, System.Globalization.CultureInfo.InvariantCulture) * 1000); }
            catch { return 0; }
        }

        // ---------- actions ----------

        private async Task<object> LocalPerformAsync(string method, object parameters, string success)
        {
            RequireAccount();
            if (backend == null) throw new SafeFailure("请先登录工作台账号。");
            if (localBusy) throw new SafeFailure("上一个操作还在进行，请稍候。");
            if (!backend.Started && (legacyRunning || LegacyIsRunning)) throw new SafeFailure(LegacyText);
            localBusy = true;
            try
            {
                await backend.Call(method, parameters);
                object status;
                try { status = await ReadLocalStatus(); }
                catch (SafeFailure) { status = lastLocal; }
                return new { status = status, message = success };
            }
            finally { localBusy = false; }
        }

        private Task<object> RegisterDeviceAsync(string name)
        {
            name = (name ?? "").Trim();
            if (name.Length == 0 || name.Length > 80) throw new SafeFailure("请填写 1 到 80 个字符的电脑名称。");
            if (!HasRegistrationKey) throw new SafeFailure("此版本没有配置设备登记，请联系提供者。");
            return LocalPerformAsync("register_device", new { name = name, registration_key = config.deviceRegistrationKey },
                "这台电脑已登记。可选择授权方式，或绑定手机验证器。");
        }

        private async Task<object> TotpSetupAsync(LocalBackend target = null)
        {
            RequireAccount();
            LocalBackend backend = target ?? this.backend;
            if (backend == null) throw new SafeFailure("请先登录工作台账号。");
            if (localBusy) throw new SafeFailure("上一个操作还在进行，请稍候。");
            localBusy = true;
            try
            {
                Dictionary<string, object> reply = Json.Read<Dictionary<string, object>>(await backend.Call("totp_setup"));
                object qr, label, manualKey, issuer, algorithm, digits, period;
                if (reply == null || !reply.TryGetValue("qr_png", out qr) || !(qr is string)) throw new SafeFailure("验证器二维码无法显示，请重试。");
                reply.TryGetValue("label", out label);
                reply.TryGetValue("manual_key", out manualKey);
                reply.TryGetValue("issuer", out issuer);
                reply.TryGetValue("algorithm", out algorithm);
                reply.TryGetValue("digits", out digits);
                reply.TryGetValue("period", out period);
                string key = manualKey as string ?? "";
                if (key.Length > 0 && !Regex.IsMatch(key, @"\A[A-Z2-7]{16,128}\z"))
                    throw new SafeFailure("验证器设置信息无法使用，请重试。");
                if ((algorithm != null && !String.Equals(algorithm as string, "SHA1", StringComparison.Ordinal)) ||
                    (digits != null && Convert.ToString(digits) != "6") || (period != null && Convert.ToString(period) != "30"))
                    throw new SafeFailure("验证器参数暂不受支持，请更新程序。");
                // Setup material is returned only to the trusted local shell. Never
                // include it in status, notifications, snapshots or persistent state.
                return new { qr = PairingData.PngDataUrl((string)qr), label = Clean(label as string, 160),
                    manualKey = key, issuer = Clean(issuer as string, 80),
                    algorithm = "SHA1", digits = 6, period = 30 };
            }
            finally { localBusy = false; }
        }

        private async Task<object> TotpConfirmAsync(string code, LocalBackend target = null)
        {
            code = (code ?? "").Trim();
            if (!Regex.IsMatch(code, @"\A[0-9]{6}\z")) throw new SafeFailure("请输入验证器上当前的 6 位数字。");
            RequireAccount();
            LocalBackend backend = target ?? this.backend;
            if (backend == null) throw new SafeFailure("请先登录工作台账号。");
            if (localBusy) throw new SafeFailure("上一个操作还在进行，请稍候。");
            localBusy = true;
            try
            {
                BackendStatus confirmed = Json.Read<BackendStatus>(await backend.Call("totp_confirm", new { code = code }));
                if (confirmed == null || !confirmed.totp_configured) throw new SafeFailure("绑定没有完成。请核对验证器上的验证码后重试。");
                if (target == null) lastLocal = LocalDto(confirmed);
                return new { status = lastLocal, message = "验证器已绑定。连接本机工具后，等验证器换出下一组新码，再告诉 AI。" };
            }
            finally { localBusy = false; }
        }

        private Task<object> SetWorkspaceAsync(string path)
        {
            path = (path ?? "").Trim();
            if (path.Length == 0 || !Path.IsPathRooted(path) || path.IndexOfAny(Path.GetInvalidPathChars()) >= 0)
                throw new SafeFailure("请填写完整的文件夹路径。");
            if (!Directory.Exists(path)) throw new SafeFailure("这个文件夹不存在，请先创建它。");
            return LocalPerformAsync("set_workspace", new { path = path }, "已保存默认工作目录。");
        }

        private Task<object> SetAuthModeAsync(string mode)
        {
            if (mode != "totp" && mode != "hybrid" && mode != "off") throw new SafeFailure("请选择有效的授权方式。");
            return LocalPerformAsync("set_auth_mode", new { mode = mode }, "已更新授权方式。请查看当前授权状态。");
        }

        private Task<object> SetLocalAccessAsync(bool enabled)
        {
            return LocalPerformAsync("set_local_access", new { enabled = enabled }, enabled ? "已开启本机快捷放行。" : "已关闭本机快捷放行，手机验证码仍可授权。");
        }

        private object PickWorkspace(string current)
        {
            string initial = Directory.Exists(current) ? current : lastWorkspace;
            string picked = FolderPicker.Pick(Handle, "选择默认工作目录", initial);
            return new { path = picked ?? "" };
        }

        private async Task AutoConnectLocalAsync()
        {
            int generation = accountGeneration;
            await sessionGate.WaitAsync();
            try
            {
                RequireGeneration(generation);
                if (backend == null || localBusy || legacyRunning || LegacyIsRunning || backend.ServiceHeldElsewhere) return;
                BackendStatus status = Json.Read<BackendStatus>(await backend.Call("status"));
                RequireGeneration(generation);
                if (status == null || !LocalBackend.CanConnect(status)) return;
                if (status.state == "connected" || status.state == "connecting" || status.state == "reconnecting") return;
                await RefreshAccountAsync();
                object result = await LocalPerformAsync("connect", null, "已自动连接本机工具。");
                RequireGeneration(generation); Emit("local", result);
            }
            catch { }
            finally { sessionGate.Release(); }
        }

        private async Task TrayDisconnectTools()
        {
            if (backend == null || !backend.Started) return;
            try
            {
                object result = await Dispatch("local.disconnect", new Dictionary<string, object>());
                Emit("local", result);
            }
            catch { }
        }

        // ---------- phone pairing (Orca Mobile) ----------

        private string pairingUrl;
        private string mobileInstallationId;
        private DateTimeOffset? mobileExpiresAt;
        private bool mobileBusy;

        private async Task<object> GenerateMobileAsync()
        {
            if (!config.Ready) throw new SafeFailure(config.Problem);
            if (mobileBusy) throw new SafeFailure("正在生成二维码，请稍候。");
            if (String.IsNullOrEmpty(mobileInstallationId) || (mobileExpiresAt.HasValue && mobileExpiresAt.Value <= DateTimeOffset.UtcNow))
            {
                mobileInstallationId = Guid.NewGuid().ToString("N");
                mobileExpiresAt = null;
            }
            mobileBusy = true;
            ClearPairing(false);
            try
            {
                LaunchReply reply = await api.Request(mobileInstallationId, "mobile", false, sessionLifetime.Token);
                // A claimed entry belongs to a phone that is already paired. Make a
                // separate offer for another phone; never reset the existing one.
                if (String.IsNullOrWhiteSpace(reply.pairingUrl))
                {
                    mobileInstallationId = Guid.NewGuid().ToString("N");
                    mobileExpiresAt = null;
                    reply = await api.Request(mobileInstallationId, "mobile", false, sessionLifetime.Token);
                    if (String.IsNullOrWhiteSpace(reply.pairingUrl)) return new { claimed = true, qr = "", expiresAt = 0L };
                }
                if (!PairingData.ValidMobileUrl(reply.pairingUrl)) throw new SafeFailure("手机配对信息无效，请重新生成。");
                if (!reply.localExpiresAt.HasValue || reply.localExpiresAt.Value <= DateTimeOffset.UtcNow)
                {
                    mobileInstallationId = null; mobileExpiresAt = null;
                    throw new SafeFailure("手机配对码已过期，请重新生成。");
                }
                string qr = PairingData.PngDataUrl(reply.qrPngBase64);
                pairingUrl = reply.pairingUrl;
                mobileExpiresAt = reply.localExpiresAt.Value;
                return new { claimed = false, qr = qr, expiresAt = mobileExpiresAt.Value.ToUnixTimeMilliseconds() };
            }
            catch (HttpRequestException failure) { throw new SafeFailure(NetworkPolicy.Explain(failure)); }
            catch (OperationCanceledException) { throw new SafeFailure(closing ? "程序正在退出。" : "生成超时，请重试。"); }
            finally { mobileBusy = false; }
        }

        private void ClearPairing(bool discardInstallation)
        {
            pairingUrl = null;
            if (discardInstallation) { mobileInstallationId = null; mobileExpiresAt = null; Emit("mobileExpired", new { }); }
        }

        private object CopyPairing()
        {
            if (String.IsNullOrEmpty(pairingUrl) || !mobileExpiresAt.HasValue || mobileExpiresAt.Value <= DateTimeOffset.UtcNow)
                throw new SafeFailure("二维码已过期，请重新生成。");
            try { Clipboard.SetText(pairingUrl); }
            catch { throw new SafeFailure("剪贴板暂时不可用，请稍后重试。"); }
            return new { message = "已复制配对码。请只粘贴到官方 Orca Mobile 中。" };
        }
    }
}
