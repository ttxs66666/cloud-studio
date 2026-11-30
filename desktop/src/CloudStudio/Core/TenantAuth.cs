using System;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class TenantWorkbench
    {
        public string id { get; set; }
        public string kind { get; set; }
        public string displayName { get; set; }
        public string origin { get; set; }
        public string localChannel { get; set; }
        public bool mobilePairing { get; set; }
    }

    internal sealed class TenantProfile
    {
        public string accountId { get; set; }
        public string username { get; set; }
        public string displayName { get; set; }
        public string instanceId { get; set; }
        public string origin { get; set; }
        public string role { get; set; }
        public bool legacyDeviceScope { get; set; }
        // Opt-in capabilities: older login/session servers omit them and stay denied.
        public bool canViewInstanceInventory { get; set; }
        public bool canManageAccounts { get; set; }
        public bool canCreateIsolatedInstance { get; set; }
        public string legacyBuildId { get; set; }
        public string accessToken { get; set; }
        public string accessExpiresAt { get; set; }
        public TenantWorkbench[] workbenches { get; set; }
        [System.Web.Script.Serialization.ScriptIgnore]
        public bool HasT3 { get { ValidateWorkbenches(); return workbenches != null && workbenches.Any(w => w.id == "t3"); } }
        [System.Web.Script.Serialization.ScriptIgnore]
        public bool HasOrca { get { ValidateWorkbenches(); return workbenches == null || workbenches.Any(w => w.id == "orca"); } }

        public bool CanReportInventoryRelayBindings()
        { return canViewInstanceInventory && legacyDeviceScope && HasT3 && HasOrca; }

        public void ValidateWorkbenches()
        {
            if (workbenches == null) return; // Existing login servers remain single-workbench.
            if (workbenches.Length < 1 || workbenches.Length > 2) throw new SafeFailure("工作室权限信息无法使用，请重新登录。");
            Uri profileOrigin;
            if (!LauncherConfig.ValidOrigin(origin, out profileOrigin)) throw new SafeFailure("工作室权限信息无法使用，请重新登录。");
            bool orca = false, t3 = false;
            foreach (TenantWorkbench item in workbenches)
            {
                Uri declared;
                if (item == null || !LauncherConfig.ValidOrigin(item.origin, out declared) ||
                    !String.Equals(declared.GetLeftPart(UriPartial.Authority), profileOrigin.GetLeftPart(UriPartial.Authority), StringComparison.OrdinalIgnoreCase) ||
                    item.localChannel != item.id || item.kind != item.id)
                    throw new SafeFailure("工作室权限信息无法使用，请重新登录。");
                if (item.id == "orca" && !orca) orca = true;
                else if (item.id == "t3" && !t3 && (legacyDeviceScope || workbenches.Length == 1)) t3 = true;
                else throw new SafeFailure("此账号没有对应工作室权限。");
            }
            if (!orca && !t3) throw new SafeFailure("工作室权限信息无法使用，请重新登录。");
        }

        public LauncherConfig Configuration()
        {
            ValidateWorkbenches();
            if (!SafeId(accountId) || !SafeId(instanceId) || !ValidSecret(accessToken))
                throw new SafeFailure("登录信息无法使用，请重新登录。");
            DateTimeOffset expires;
            if (!PairingData.TryReadExpiry(accessExpiresAt, out expires) || expires <= DateTimeOffset.UtcNow)
                throw new SafeFailure("登录信息已过期，请重新登录。");
            LauncherConfig config = LauncherConfig.Validate(new LauncherConfig { baseUrl = origin, invite = accessToken,
                deviceRegistrationKey = accessToken, buildId = legacyDeviceScope ? legacyBuildId : "tenant-account" });
            if (!config.Ready) throw new SafeFailure("登录信息无法使用，请重新登录。");
            return config;
        }
        internal static bool SafeId(string value)
        { return !String.IsNullOrWhiteSpace(value) && value.Length <= 128 && !LauncherConfig.ContainsControl(value); }
        internal static bool ValidSecret(string value)
        { return value != null && value.Length >= 16 && value.Length <= 8192 && !LauncherConfig.ContainsControl(value); }
    }

    internal sealed class TenantReply
    {
        public bool ok { get; set; }
        public string sessionToken { get; set; }
        public string expiresAt { get; set; }
        public TenantProfile profile { get; set; }
        public void Validate()
        {
            DateTimeOffset expiry;
            if (!ok || !TenantProfile.ValidSecret(sessionToken) || !PairingData.TryReadExpiry(expiresAt, out expiry) ||
                expiry <= DateTimeOffset.UtcNow || profile == null) throw new SafeFailure("登录信息无法使用，请重新登录。");
            profile.Configuration();
        }
    }

    internal sealed class TenantSessionExpired : Exception { }

    internal sealed class TenantAuthClient : IDisposable
    {
        private readonly Uri origin;
        private readonly HttpClient client;
        public TenantAuthClient(string authOrigin, HttpMessageHandler handler = null)
        {
            origin = new Uri(authOrigin);
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(20);
        }
        public Task<TenantReply> Login(string username, string password, string installationId, CancellationToken token)
        { return Post("/_tenant/login", new { username, password, installationId }, token, true); }
        public Task<TenantReply> RegisterWithInvite(string inviteCode, string username, string displayName, string password, string installationId, CancellationToken token)
        { return Post("/_tenant/register", new { inviteCode, username, displayName, password, installationId }, token, true); }
        public Task<TenantReply> Session(string sessionToken, string installationId, CancellationToken token,
            TenantProfile authenticatedProfile = null, string legacyBackendRoot = null)
        {
            return Post("/_tenant/session", new { sessionToken, installationId }, token, false,
                inventoryRoot: authenticatedProfile != null && authenticatedProfile.CanReportInventoryRelayBindings() ? legacyBackendRoot : null);
        }
        public async Task Logout(string sessionToken, string installationId)
        {
            using (CancellationTokenSource timeout = new CancellationTokenSource(5000))
            { try { await Post("/_tenant/logout", new { sessionToken, installationId }, timeout.Token, false, false); } catch { } }
        }
        private async Task<TenantReply> Post(string path, object payload, CancellationToken token, bool login, bool validate = true,
            string inventoryRoot = null)
        {
            using var content = new StringContent(Json.Write(payload), Encoding.UTF8, "application/json");
            using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(origin, path)) { Content = content };
            if (inventoryRoot != null)
            {
                token.ThrowIfCancellationRequested();
                InventoryRelayBinding.AddHeaders(request, inventoryRoot);
            }
            using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token))
            {
                int status = (int)response.StatusCode;
                if (status == 400 || status == 409)
                {
                    if (!login) throw new TenantSessionExpired();
                    throw new SafeFailure(status == 409 ? "该登录账号已存在，请换一个用户名。" : "请检查填写的邀请码、账号、昵称与密码格式。");
                }
                if (status == 401 || status == 403)
                {
                    if (!login) throw new TenantSessionExpired();
                    throw new SafeFailure(path == "/_tenant/register" ? "邀请码无效、已使用或已过期。" : "账号或密码不正确，或账号暂不可用。");
                }
                if (status == 429) throw new SafeFailure("登录尝试较频繁，请稍后重试。");
                if (!response.IsSuccessStatusCode) throw new SafeFailure("登录服务暂不可用，请稍后重试。");
                if (!validate) return null;
                if (response.Content.Headers.ContentLength.GetValueOrDefault() > 65536) throw new SafeFailure("登录信息无法使用，请重新登录。");
                using (Stream stream = await response.Content.ReadAsStreamAsync())
                using (MemoryStream buffer = new MemoryStream())
                {
                    byte[] block = new byte[4096]; int count;
                    while ((count = await stream.ReadAsync(block, 0, block.Length, token)) > 0)
                    { if (buffer.Length + count > 65536) throw new SafeFailure("登录信息无法使用，请重新登录。"); buffer.Write(block, 0, count); }
                    TenantReply reply;
                    try { reply = Json.Read<TenantReply>(Encoding.UTF8.GetString(buffer.ToArray())); }
                    catch { throw new SafeFailure("登录信息无法使用，请重新登录。"); }
                    if (reply == null) throw new SafeFailure("登录信息无法使用，请重新登录。");
                    reply.Validate(); return reply;
                }
            }
        }
        public void Dispose() { client.Dispose(); }
    }

    internal sealed class RememberedAccount
    {
        public string SessionToken;
        public string BrowserId; // null for records saved before 2.4.1
        public DateTime CreatedUtc;
    }

    // Store the opaque session and the ID of its local browser directory together.
    // DPAPI binds it to this Windows user; entropy binds it to this app installation.
    internal sealed class TenantSessionStore
    {
        private readonly string path;
        private readonly string signedOutPath;
        private readonly byte[] entropy;
        public TenantSessionStore(string root, string authOrigin, string installationId)
        {
            path = Path.Combine(root, "account-session.bin");
            signedOutPath = Path.Combine(root, "account-signed-out");
            entropy = Encoding.UTF8.GetBytes("OrcaWorkbench.account.v1\n" + authOrigin + "\n" + installationId);
        }
        public RememberedAccount Load()
        {
            try
            {
                if (File.Exists(signedOutPath)) return null;
                FileInfo info = new FileInfo(path);
                if (!info.Exists || info.Length > 32768) return null;
                string value = Encoding.UTF8.GetString(ProtectedData.Unprotect(File.ReadAllBytes(path), entropy, DataProtectionScope.CurrentUser));
                string[] parts = value.Split('\n');
                if (parts.Length == 1 && TenantProfile.ValidSecret(value))
                    return new RememberedAccount { SessionToken = value, CreatedUtc = info.CreationTimeUtc };
                if (parts.Length != 3 || parts[0] != "browser-v1" ||
                    !TenantScope.IsBrowserId(parts[1]) || !TenantProfile.ValidSecret(parts[2])) return null;
                return new RememberedAccount { BrowserId = parts[1], SessionToken = parts[2], CreatedUtc = info.CreationTimeUtc };
            }
            catch { return null; }
        }
        public void Save(string sessionToken, string browserId)
        {
            if (!TenantProfile.ValidSecret(sessionToken) || !TenantScope.IsBrowserId(browserId))
                throw new SafeFailure("登录信息无法保存，请重试。");
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            string pending = path + ".pending";
            byte[] payload = Encoding.UTF8.GetBytes("browser-v1\n" + browserId + "\n" + sessionToken);
            File.WriteAllBytes(pending, ProtectedData.Protect(payload, entropy, DataProtectionScope.CurrentUser));
            if (File.Exists(path)) File.Replace(pending, path, null); else File.Move(pending, path);
            if (File.Exists(signedOutPath)) File.Delete(signedOutPath);
        }
        public void Clear()
        {
            // This marker suppresses restore even if a later file deletion fails.
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            File.WriteAllText(signedOutPath, "signed-out", new UTF8Encoding(false));
            if (File.Exists(path)) File.Delete(path);
            if (File.Exists(path + ".pending")) File.Delete(path + ".pending");
        }
    }

    internal sealed class TenantScope
    {
        public string Root { get; private set; }
        public string BrowserRoot { get { return Path.Combine(Root, "WebView2"); } }
        public string BackendRoot { get; private set; }
        public string InstallationId { get; private set; }

        internal static bool IsBrowserId(string value)
        {
            Guid id;
            return Guid.TryParseExact(value, "N", out id) && id != Guid.Empty;
        }

        public string SelectOrcaBrowser(RememberedAccount restored)
        {
            if (restored != null && IsBrowserId(restored.BrowserId))
                return Path.Combine(BrowserRoot, restored.BrowserId);

            // 2.4.0 made a fresh GUID at every account attachment. Only a successful
            // remembered login may adopt its own newest profile from that login lifetime.
            if (restored != null && restored.BrowserId == null && Directory.Exists(BrowserRoot))
            {
                var recent = new DirectoryInfo(BrowserRoot).EnumerateDirectories()
                    .Where(d => IsBrowserId(d.Name) && d.CreationTimeUtc >= restored.CreatedUtc)
                    .OrderByDescending(d => d.CreationTimeUtc).Take(2).ToArray();
                if (recent.Length > 0 && (recent.Length == 1 || recent[0].CreationTimeUtc > recent[1].CreationTimeUtc)
                    && (recent[0].Attributes & FileAttributes.ReparsePoint) == 0 && HasOrcaBrowserData(recent[0].FullName))
                    return recent[0].FullName;
            }
            return Path.Combine(BrowserRoot, Guid.NewGuid().ToString("N"));
        }

        public static bool HasOrcaBrowserData(string root)
        {
            return File.Exists(Path.Combine(root, "EBWebView", "Local State")) &&
                Directory.Exists(Path.Combine(root, "EBWebView", "Default", "Local Storage", "leveldb"));
        }

        public TenantScope(TenantProfile profile, string appRoot, string legacyInstallationId)
        {
            profile.Configuration();
            string key;
            using (SHA256 hash = SHA256.Create())
                key = BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(profile.accountId + "\n" + profile.instanceId + "\n" + profile.origin))).Replace("-", "").ToLowerInvariant();
            Root = Path.Combine(appRoot, "accounts", key);
            BackendRoot = profile.legacyDeviceScope ? LocalBackend.DefaultRoot() : Path.Combine(Root, "LocalTools");
            if (profile.legacyDeviceScope) InstallationId = legacyInstallationId;
            else
            {
                string path = Path.Combine(Root, "installation-id.txt"); Guid value;
                string saved = File.Exists(path) ? File.ReadAllText(path).Trim() : "";
                InstallationId = Guid.TryParseExact(saved, "N", out value) ? saved : Guid.NewGuid().ToString("N");
                Directory.CreateDirectory(Root); File.WriteAllText(path, InstallationId, new UTF8Encoding(false));
            }
        }
    }
}
