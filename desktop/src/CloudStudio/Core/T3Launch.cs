using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class T3LaunchReply
    {
        public bool ok { get; set; }
        public string url { get; set; }
        public string pairingUrl { get; set; }
        public string qrPngBase64 { get; set; }
        public string expiresAt { get; set; }
    }

    // The account credential stays in native memory. This client has no shared
    // browser cookies and never writes request/response bodies to diagnostics.
    internal sealed class T3LaunchClient : IDisposable
    {
        private readonly HttpClient client;
        private readonly LauncherConfig config;
        public T3LaunchClient(LauncherConfig config, HttpMessageHandler handler = null)
        {
            this.config = config;
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false, UseCookies = false });
            client.Timeout = TimeSpan.FromSeconds(25);
        }
        public async Task<bool> BrowserAuthorized(string cookieName, string cookieValue, CancellationToken cancellation)
        {
            using (HttpRequestMessage request = new HttpRequestMessage(HttpMethod.Get, config.baseUrl + "/api/auth/session"))
            {
                request.Headers.Add("Cookie", cookieName + "=" + cookieValue);
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation))
                {
                    int status = (int)response.StatusCode;
                    if (status == 401 || status == 403) return false;
                    if (!response.IsSuccessStatusCode) throw new SafeFailure("暂时无法验证 T3 Code 浏览器授权，请稍后重试。");
                    var session = await ReadReply<System.Collections.Generic.Dictionary<string, object>>(response, cancellation);
                    object authenticated;
                    return session != null && session.TryGetValue("authenticated", out authenticated) && true.Equals(authenticated);
                }
            }
        }
        public async Task<T3LaunchReply> Launch(string installationId, string scope, CancellationToken cancellation)
        {
            if (scope != "runtime" && scope != "mobile") throw new SafeFailure("连接方式不正确。");
            using (HttpRequestMessage request = new HttpRequestMessage(HttpMethod.Post, config.baseUrl + "/_t3/launch"))
            {
                request.Headers.Authorization = new System.Net.Http.Headers.AuthenticationHeaderValue("Bearer", config.invite);
                request.Content = new StringContent(Json.Write(new { installationId, scope }), Encoding.UTF8, "application/json");
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation))
                {
                    int status = (int)response.StatusCode;
                    if (status == 401 || status == 403)
                        throw new SafeFailure("T3 Code 连接权限已失效，请重新登录。");
                    if (status == 429) throw new SafeFailure("刚生成过配对链接，请等几秒后再试。");
                    if (!response.IsSuccessStatusCode) throw new SafeFailure("T3 Code 连接服务暂不可用，请稍后再试。");
                    T3LaunchReply result = await ReadReply<T3LaunchReply>(response, cancellation);
                    DateTimeOffset expiry;
                    if (result == null || !result.ok || !PairingData.TryReadExpiry(result.expiresAt, out expiry) || expiry <= DateTimeOffset.UtcNow ||
                        !ValidUrl(config, result.pairingUrl, false) ||
                        (scope == "runtime" && (!ValidUrl(config, result.url, true) ||
                            new Uri(result.url).Fragment != new Uri(result.pairingUrl).Fragment)))
                        throw new SafeFailure("T3 Code 连接信息无效或已过期。");
                    return result;
                }
            }
        }

        private static async Task<T> ReadReply<T>(HttpResponseMessage response, CancellationToken cancellation)
        {
            using (Stream source = await response.Content.ReadAsStreamAsync())
            using (MemoryStream buffer = new MemoryStream())
            {
                byte[] block = new byte[4096]; int count;
                while ((count = await source.ReadAsync(block, 0, block.Length, cancellation)) > 0)
                {
                    if (buffer.Length + count > 1024 * 1024) throw new SafeFailure("T3 Code 连接信息无效。");
                    buffer.Write(block, 0, count);
                }
                try { return Json.Read<T>(Encoding.UTF8.GetString(buffer.ToArray())); }
                catch { throw new SafeFailure("T3 Code 连接信息无效。"); }
            }
        }
        internal static bool ValidUrl(LauncherConfig config, string value, bool runtime)
        {
            if (String.IsNullOrEmpty(value) || value.Length > 16384 || !config.IsSameOrigin(value)) return false;
            Uri uri = new Uri(value);
            if (uri.Query.Length != 0 || uri.AbsolutePath != (runtime ? "/_t3/pair" : "/pair") ||
                !uri.Fragment.StartsWith("#token=", StringComparison.Ordinal)) return false;
            // v0.1.11 emits a literal 12-character pairing code from this
            // alphabet. Validate the original fragment, without URL decoding:
            // encoded aliases and duplicate/extra parameters are not official codes.
            int fragmentAt = value.IndexOf('#');
            return fragmentAt >= 0 && System.Text.RegularExpressions.Regex.IsMatch(
                value.Substring(fragmentAt), @"\A#token=[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{12}\z",
                System.Text.RegularExpressions.RegexOptions.CultureInvariant);
        }
        public void Dispose() { client.Dispose(); }
    }
}
