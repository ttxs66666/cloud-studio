using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    // Native bridge client for Cloud Studio account management, one-time invite links,
    // and self-service password change. Access tokens stay in native memory only.
    internal sealed class AccountManagementClient : IDisposable
    {
        private const int MaxBody = 512 * 1024;
        private static readonly Regex IdPattern = new Regex(@"\A[A-Za-z0-9_.-]{1,80}\z", RegexOptions.CultureInvariant);
        private static readonly Regex UsernamePattern = new Regex(@"\A[A-Za-z0-9_.@-]{1,80}\z", RegexOptions.CultureInvariant);
        private readonly HttpClient client;

        internal AccountManagementClient(HttpMessageHandler handler = null)
        {
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(20);
        }

        internal async Task<object> ListAsync(TenantProfile profile, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            var root = await SendJsonAsync(profile, HttpMethod.Get, "/_access/accounts", null, current, ct);
            return new
            {
                accounts = ProjectAccounts(Field(root, "accounts")),
                invites = ProjectInvites(Field(root, "invites")),
                instances = ProjectInstances(Field(root, "instances")),
                audit = ProjectAudit(Field(root, "audit"))
            };
        }

        internal async Task<object> CreateAccountAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string username = CleanUsername(Field(args, "username") as string);
            string displayName = CleanDisplayName(Field(args, "displayName") as string);
            string password = CleanPassword(Field(args, "password") as string);
            string instanceId = CleanId(Field(args, "instanceId") as string, "请选择目标工作室。");
            string role = CleanRole(Field(args, "role") as string ?? "member");
            var root = await SendJsonAsync(profile, HttpMethod.Post, "/_access/accounts",
                new { username, displayName, password, instanceId, role }, current, ct);
            return new { account = ProjectAccount(Field(root, "account") as Dictionary<string, object>) };
        }

        internal async Task<object> UpdateAccountAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string accountId = CleanId(Field(args, "accountId") as string, "无效的账号编号。");
            var payload = new Dictionary<string, object>();
            if (args.ContainsKey("displayName") && args["displayName"] != null)
                payload["displayName"] = CleanDisplayName(args["displayName"] as string);
            if (args.ContainsKey("role") && args["role"] != null)
                payload["role"] = CleanRole(args["role"] as string);
            if (args.ContainsKey("instanceId") && args["instanceId"] != null)
                payload["instanceId"] = CleanId(args["instanceId"] as string, "目标工作室无效。");
            if (args.ContainsKey("enabled") && args["enabled"] is bool enabled)
                payload["enabled"] = enabled;
            if (payload.Count == 0) throw new SafeFailure("没有需要修改的账号属性。");
            var root = await SendJsonAsync(profile, new HttpMethod("PATCH"), "/_access/accounts/" + Uri.EscapeDataString(accountId),
                payload, current, ct);
            return new { account = ProjectAccount(Field(root, "account") as Dictionary<string, object>) };
        }

        internal async Task<object> ResetPasswordAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string accountId = CleanId(Field(args, "accountId") as string, "无效的账号编号。");
            bool generate = Field(args, "generate") is bool g && g;
            object body = generate ? (object)new { generate = true } : new { password = CleanPassword(Field(args, "password") as string) };
            var root = await SendJsonAsync(profile, HttpMethod.Post, "/_access/accounts/" + Uri.EscapeDataString(accountId) + "/reset-password",
                body, current, ct);
            return new
            {
                account = ProjectAccount(Field(root, "account") as Dictionary<string, object>),
                generatedPassword = Field(root, "generatedPassword") as string ?? ""
            };
        }

        internal async Task<object> RevokeSessionsAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string accountId = CleanId(Field(args, "accountId") as string, "无效的账号编号。");
            var root = await SendJsonAsync(profile, HttpMethod.Post, "/_access/accounts/" + Uri.EscapeDataString(accountId) + "/revoke-sessions",
                new { }, current, ct);
            return new { revokedSessions = ToInt(Field(root, "revokedSessions")) };
        }

        internal async Task<object> DeleteAccountAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string accountId = CleanId(Field(args, "accountId") as string, "无效的账号编号。");
            await SendJsonAsync(profile, HttpMethod.Delete, "/_access/accounts/" + Uri.EscapeDataString(accountId), null, current, ct);
            return new { deleted = true };
        }

        internal async Task<object> CreateInviteAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string instanceId = CleanId(Field(args, "instanceId") as string, "请选择目标工作室。");
            string role = CleanRole(Field(args, "role") as string ?? "member");
            int ttlHours = ToInt(Field(args, "ttlHours"), 24);
            if (ttlHours < 1 || ttlHours > 720) throw new SafeFailure("邀请码有效期需在 1 至 720 小时之间。");
            string note = (Field(args, "note") as string ?? "").Trim();
            if (note.Length > 64 || LauncherConfig.ContainsControl(note)) throw new SafeFailure("备注需在 64 个字符以内。");
            var root = await SendJsonAsync(profile, HttpMethod.Post, "/_access/accounts/invites",
                new { instanceId, role, ttlHours, note }, current, ct);
            return new
            {
                invite = ProjectInvite(Field(root, "invite") as Dictionary<string, object>),
                inviteCode = Field(root, "inviteCode") as string ?? ""
            };
        }

        internal async Task<object> RevokeInviteAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            RequireAdmin(profile, current, ct);
            string inviteId = CleanId(Field(args, "inviteId") as string, "无效的邀请码编号。");
            await SendJsonAsync(profile, HttpMethod.Delete, "/_access/accounts/invites/" + Uri.EscapeDataString(inviteId), null, current, ct);
            return new { revoked = true };
        }

        internal async Task<object> ChangeOwnPasswordAsync(TenantProfile profile, Dictionary<string, object> args, Func<bool> current, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            if (profile == null || current == null || !current()) throw new SafeFailure("请先登录工作室账号。");
            string currentPassword = Field(args, "currentPassword") as string ?? "";
            if (currentPassword.Length == 0 || currentPassword.Length > 1024) throw new SafeFailure("请输入当前密码。");
            string newPassword = CleanPassword(Field(args, "newPassword") as string);
            if (currentPassword == newPassword) throw new SafeFailure("新密码不能与当前密码相同。");
            var root = await SendJsonAsync(profile, HttpMethod.Post, "/_access/account-password",
                new { currentPassword, newPassword }, current, ct);
            return new { ok = true, revokedOtherSessions = ToInt(Field(root, "revokedOtherSessions")) };
        }

        private async Task<Dictionary<string, object>> SendJsonAsync(TenantProfile profile, HttpMethod method, string path,
            object payload, Func<bool> current, CancellationToken ct)
        {
            LauncherConfig config = profile.Configuration();
            using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct))
            using (var request = new HttpRequestMessage(method, config.baseUrl + path))
            {
                deadline.CancelAfter(TimeSpan.FromSeconds(20));
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.invite);
                request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
                request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
                if (payload != null)
                    request.Content = new StringContent(Json.Write(payload), Encoding.UTF8, "application/json");
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token))
                {
                    ct.ThrowIfCancellationRequested();
                    if (current == null || !current()) throw new SafeFailure("账号或权限已变化，请重新操作。");
                    string body = await ReadBodyAsync(response.Content, deadline.Token);
                    Dictionary<string, object> map = null;
                    try { map = Json.Read<Dictionary<string, object>>(body); } catch { }
                    if (!response.IsSuccessStatusCode)
                    {
                        string serverMsg = map == null ? null : Field(map, "message") as string;
                        throw new SafeFailure(SafeErrorMessage((int)response.StatusCode, serverMsg));
                    }
                    if (map == null || (map.ContainsKey("ok") && !(map["ok"] is bool ok && ok)))
                        throw new SafeFailure("服务器返回的账号信息无法识别。");
                    return map;
                }
            }
        }

        private static string SafeErrorMessage(int status, string message)
        {
            if (!String.IsNullOrWhiteSpace(message) && message.Length <= 120 && !LauncherConfig.ContainsControl(message) &&
                Regex.IsMatch(message, @"[\u4e00-\u9fff]"))
                return message.Trim();
            switch (status)
            {
                case 401: return "登录凭据已失效，请重新登录。";
                case 403: return "当前账号没有管理员权限，或当前密码不正确。";
                case 404: return "找不到目标账号或服务器暂不支持账号管理接口。";
                case 409: return "账号冲突或受保护账号不允许此操作。";
                case 429: return "操作过于频繁，请稍后再试。";
                default: return "账号操作未完成，请稍后重试。";
            }
        }

        private static void RequireAdmin(TenantProfile profile, Func<bool> current, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            if (profile == null || !profile.canManageAccounts) throw new SafeFailure("当前账号没有账号管理权限。");
            if (current == null || !current()) throw new SafeFailure("账号或权限已变化，请重新操作。");
        }

        private static string CleanUsername(string value)
        {
            string s = (value ?? "").Trim();
            if (!UsernamePattern.IsMatch(s)) throw new SafeFailure("用户名仅支持 1~80 位字母、数字、点、下划线、@ 或短横线。");
            return s;
        }

        private static string CleanDisplayName(string value)
        {
            string s = (value ?? "").Trim();
            if (s.Length < 1 || s.Length > 64 || LauncherConfig.ContainsControl(s)) throw new SafeFailure("显示名称需为 1~64 个可显示字符。");
            return s;
        }

        private static string CleanPassword(string value)
        {
            if (String.IsNullOrEmpty(value) || value.Length < 8 || value.Length > 128 || LauncherConfig.ContainsControl(value))
                throw new SafeFailure("密码需为 8~128 个可显示字符。");
            return value;
        }

        private static string CleanId(string value, string err)
        {
            string s = (value ?? "").Trim();
            if (!IdPattern.IsMatch(s)) throw new SafeFailure(err);
            return s;
        }

        private static string CleanRole(string value)
        {
            if (value != "admin" && value != "member") throw new SafeFailure("角色仅支持 admin 或 member。");
            return value;
        }

        private static object[] ProjectAccounts(object raw)
        {
            var list = new List<object>();
            if (raw is IList rows)
                foreach (object row in rows)
                    if (row is Dictionary<string, object> m) list.Add(ProjectAccount(m));
            return list.ToArray();
        }

        private static object ProjectAccount(Dictionary<string, object> m)
        {
            if (m == null) return null;
            return new
            {
                accountId = SafeStr(m, "accountId", 80),
                username = SafeStr(m, "username", 80),
                displayName = SafeStr(m, "displayName", 80),
                instanceId = SafeStr(m, "instanceId", 80),
                role = SafeStr(m, "role", 16),
                enabled = Field(m, "enabled") is bool e && e,
                @protected = Field(m, "protected") is bool p && p,
                source = SafeStr(m, "source", 32),
                activeSessions = ToInt(Field(m, "activeSessions")),
                createdAt = ToLong(Field(m, "createdAt")),
                updatedAt = ToLong(Field(m, "updatedAt")),
                lastLoginAt = ToLong(Field(m, "lastLoginAt"))
            };
        }

        private static object[] ProjectInvites(object raw)
        {
            var list = new List<object>();
            if (raw is IList rows)
                foreach (object row in rows)
                    if (row is Dictionary<string, object> m) list.Add(ProjectInvite(m));
            return list.ToArray();
        }

        private static object ProjectInvite(Dictionary<string, object> m)
        {
            if (m == null) return null;
            return new
            {
                inviteId = SafeStr(m, "inviteId", 80),
                instanceId = SafeStr(m, "instanceId", 80),
                role = SafeStr(m, "role", 16),
                note = SafeStr(m, "note", 80),
                createdBy = SafeStr(m, "createdBy", 80),
                createdAt = ToLong(Field(m, "createdAt")),
                expiresAt = ToLong(Field(m, "expiresAt")),
                status = SafeStr(m, "status", 24)
            };
        }

        private static object[] ProjectInstances(object raw)
        {
            var list = new List<object>();
            if (raw is IList rows)
                foreach (object row in rows)
                    if (row is Dictionary<string, object> m)
                        list.Add(new { id = SafeStr(m, "id", 80), kind = SafeStr(m, "kind", 32), displayName = SafeStr(m, "displayName", 80) });
            return list.ToArray();
        }

        private static object[] ProjectAudit(object raw)
        {
            var list = new List<object>();
            if (raw is IList rows)
                foreach (object row in rows)
                    if (row is Dictionary<string, object> m)
                        list.Add(new
                        {
                            at = ToLong(Field(m, "at")),
                            actor = SafeStr(m, "actor", 80),
                            action = SafeStr(m, "action", 64),
                            target = SafeStr(m, "target", 80),
                            detail = SafeStr(m, "detail", 160)
                        });
            return list.ToArray();
        }

        private static object Field(Dictionary<string, object> map, string key)
        { return map != null && map.TryGetValue(key, out object v) ? v : null; }

        private static string SafeStr(Dictionary<string, object> map, string key, int max)
        {
            string s = Field(map, key) as string ?? "";
            return LauncherConfig.ContainsControl(s) ? "" : (s.Length > max ? s.Substring(0, max) : s);
        }

        private static int ToInt(object value, int fallback = 0)
        {
            if (value is int i) return i;
            if (value is long l) return (int)l;
            if (value is double d) return (int)d;
            return fallback;
        }

        private static long ToLong(object value)
        {
            if (value is long l) return l;
            if (value is int i) return i;
            if (value is double d) return (long)d;
            return 0;
        }

        private static async Task<string> ReadBodyAsync(HttpContent content, CancellationToken ct)
        {
            if (content == null) return "";
            if (content.Headers.ContentLength.GetValueOrDefault() > MaxBody) throw new SafeFailure("服务器返回数据过大。");
            using (Stream source = await content.ReadAsStreamAsync())
            using (var buffer = new MemoryStream())
            {
                byte[] block = new byte[4096];
                int count;
                while ((count = await source.ReadAsync(block, 0, block.Length, ct)) > 0)
                {
                    if (buffer.Length + count > MaxBody) throw new SafeFailure("服务器返回数据过大。");
                    buffer.Write(block, 0, count);
                }
                return Encoding.UTF8.GetString(buffer.ToArray());
            }
        }

        public void Dispose() { client.Dispose(); }
    }

    internal static class AccountManagementTests
    {
        private sealed class Handler : HttpMessageHandler
        {
            public string LastMethod, LastPath, LastAuth, LastBody;
            public HttpStatusCode Status = HttpStatusCode.OK;
            public string Reply = "{\"ok\":true}";

            protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
            {
                LastMethod = request.Method.Method;
                LastPath = request.RequestUri.AbsolutePath;
                LastAuth = request.Headers.Authorization?.ToString();
                LastBody = request.Content == null ? null : await request.Content.ReadAsStringAsync();
                return new HttpResponseMessage(Status) { Content = new StringContent(Reply, Encoding.UTF8, "application/json") };
            }
        }

        internal static void Run(List<string> passed)
        {
            RunAsync(passed).GetAwaiter().GetResult();
        }

        private static async Task RunAsync(List<string> passed)
        {
            var admin = new TenantProfile
            {
                accountId = "admin",
                instanceId = "primary",
                origin = "https://studio.example.test",
                accessToken = "offline-admin-token-1234567890",
                accessExpiresAt = DateTimeOffset.UtcNow.AddHours(1).ToString("O"),
                canManageAccounts = true,
                canViewInstanceInventory = true
            };
            var member = new TenantProfile
            {
                accountId = "member1",
                instanceId = "primary",
                origin = "https://studio.example.test",
                accessToken = "offline-member-token-1234567890",
                accessExpiresAt = DateTimeOffset.UtcNow.AddHours(1).ToString("O"),
                canManageAccounts = false
            };

            var handler = new Handler();
            using (var client = new AccountManagementClient(handler))
            {
                handler.Reply = "{\"ok\":true,\"accounts\":[{\"accountId\":\"admin\",\"username\":\"admin\",\"displayName\":\"管理员\",\"instanceId\":\"primary\",\"role\":\"admin\",\"enabled\":true,\"protected\":true,\"source\":\"config\",\"activeSessions\":1}],\"invites\":[],\"instances\":[{\"id\":\"primary\",\"kind\":\"orca\",\"displayName\":\"主工作室\"}],\"audit\":[]}";
                string listed = Json.Write(await client.ListAsync(admin, () => true, CancellationToken.None));
                if (handler.LastMethod != "GET" || handler.LastPath != "/_access/accounts" || !listed.Contains("\"username\":\"admin\""))
                    throw new InvalidOperationException("account-mgmt-list");
                passed.Add("account-mgmt-list");

                bool denied = false;
                try { await client.ListAsync(member, () => true, CancellationToken.None); } catch (SafeFailure) { denied = true; }
                if (!denied) throw new InvalidOperationException("account-mgmt-member-denied");
                passed.Add("account-mgmt-member-denied");

                handler.Reply = "{\"ok\":true,\"revokedOtherSessions\":2}";
                string changed = Json.Write(await client.ChangeOwnPasswordAsync(member,
                    new Dictionary<string, object> { ["currentPassword"] = "OldPass!1234", ["newPassword"] = "NewPass!5678" },
                    () => true, CancellationToken.None));
                if (handler.LastPath != "/_access/account-password" || !changed.Contains("\"revokedOtherSessions\":2"))
                    throw new InvalidOperationException("account-mgmt-change-own-password");
                passed.Add("account-mgmt-change-own-password");
            }
        }
    }
}
