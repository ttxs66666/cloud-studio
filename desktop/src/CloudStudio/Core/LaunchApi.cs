using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class LaunchReply
    {
        public bool ok { get; set; }
        public string url { get; set; }
        public string pairingUrl { get; set; }
        public string qrPngBase64 { get; set; }
        public string expiresAt { get; set; }
        public bool? connected { get; set; }
        public bool? claimed { get; set; }
        public int leaseSeconds { get; set; }
        internal DateTimeOffset? localExpiresAt;
        // Deliberately do not deserialize or display arbitrary server messages.
    }

    // Cloud access broker client (ported unchanged from the original launcher).
    internal sealed class LaunchApi : IRuntimeTransport, IDisposable
    {
        private readonly LauncherConfig config;
        private readonly HttpClient client;
        public LaunchApi(LauncherConfig configuration)
        {
            NetworkPolicy.Configure();
            config = configuration;
            // Direct access for this process only. No system or browser proxy
            // setting is modified; TLS validation stays standard.
            client = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(20);
        }
        public Task<LaunchReply> Request(string installationId, string scope, bool reset, CancellationToken token)
        {
            if (scope != "mobile") throw new SafeFailure("电脑连接缺少会话信息，请重新打开程序。");
            return Post("/_access/launch", new { invite = config.invite, installationId = installationId, scope = scope, reset = reset }, 20, token);
        }
        public Task<LaunchReply> LaunchRuntime(string installationId, string sessionId, bool reset, CancellationToken token)
        {
            return Post("/_access/launch", new { invite = config.invite, installationId = installationId, sessionId = sessionId, scope = "runtime", reset = reset }, 20, token);
        }
        public Task<LaunchReply> Heartbeat(string installationId, string sessionId, CancellationToken token)
        {
            return Post("/_access/heartbeat", new { invite = config.invite, installationId = installationId, sessionId = sessionId }, 5, token);
        }
        public Task<LaunchReply> Disconnect(string installationId, string sessionId, CancellationToken token)
        {
            return Post("/_access/disconnect", new { invite = config.invite, installationId = installationId, sessionId = sessionId }, 5, token);
        }
        private async Task<LaunchReply> Post(string path, object payload, int timeoutSeconds, CancellationToken token)
        {
            if (!config.Ready) throw new SafeFailure(config.Problem);
            string body = Json.Write(payload);
            using (CancellationTokenSource deadline = CancellationTokenSource.CreateLinkedTokenSource(token))
            using (StringContent content = new StringContent(body, Encoding.UTF8, "application/json"))
            using (HttpRequestMessage request = new HttpRequestMessage(HttpMethod.Post, new Uri(config.Origin, path)))
            {
                deadline.CancelAfter(TimeSpan.FromSeconds(timeoutSeconds));
                request.Content = content;
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token))
                {
                    DateTimeOffset receivedAt = DateTimeOffset.UtcNow;
                    DateTimeOffset? serverDate = response.Headers.Date;
                    int status = (int)response.StatusCode;
                    if (status == 429) throw new SafeFailure("请求较频繁，请稍等片刻后重试。");
                    if (status == 409) throw new SafeFailure(path == "/_access/launch" ? "连接正在处理或会话已更新，请稍后重试。" : "当前会话已由其他窗口接管。", true);
                    if (status == 401 || status == 403) throw new SafeFailure("访问邀请已失效或未获授权，请联系提供者。");
                    if (status == 407) throw new SafeFailure("系统代理要求身份验证，请检查当前代理设置后重试。");
                    if (!response.IsSuccessStatusCode) throw new SafeFailure("服务暂时无法连接，请稍后重试。");
                    if (response.Content.Headers.ContentLength.GetValueOrDefault() > 4 * 1024 * 1024)
                        throw new SafeFailure("服务返回的信息无法使用，请稍后重试。");
                    byte[] bytes;
                    using (Stream stream = await response.Content.ReadAsStreamAsync())
                    using (MemoryStream buffer = new MemoryStream())
                    {
                        byte[] block = new byte[8192];
                        int read;
                        while ((read = await stream.ReadAsync(block, 0, block.Length, deadline.Token)) > 0)
                        {
                            if (buffer.Length + read > 4 * 1024 * 1024) throw new SafeFailure("服务返回的信息无法使用，请稍后重试。");
                            buffer.Write(block, 0, read);
                        }
                        bytes = buffer.ToArray();
                    }
                    LaunchReply reply;
                    try { reply = Json.Read<LaunchReply>(Encoding.UTF8.GetString(bytes)); }
                    catch { throw new SafeFailure("服务返回的信息无法使用，请稍后重试。"); }
                    if (reply == null || !reply.ok) throw new SafeFailure("本次连接未完成，请稍后重试或联系提供者。");
                    DateTimeOffset localExpiry;
                    if (PairingData.TryLocalExpiry(reply.expiresAt, serverDate, receivedAt, out localExpiry))
                        reply.localExpiresAt = localExpiry;
                    return reply;
                }
            }
        }
        public void Dispose() { client.Dispose(); }
    }

    internal static class PairingData
    {
        public static bool TryLocalExpiry(string value, DateTimeOffset? serverDate, DateTimeOffset receivedAt, out DateTimeOffset localExpiry)
        {
            localExpiry = default(DateTimeOffset);
            DateTimeOffset absoluteExpiry;
            if (!TryReadExpiry(value, out absoluteExpiry)) return false;
            // Anchor at header receipt so transfer time cannot extend a QR code.
            double remaining = (absoluteExpiry - (serverDate ?? receivedAt)).TotalSeconds;
            remaining = Math.Min(180, remaining);
            if (serverDate.HasValue) remaining -= 2;
            if (remaining <= 0) return false;
            localExpiry = receivedAt.AddSeconds(remaining);
            return true;
        }
        public static bool TryReadExpiry(string value, out DateTimeOffset expiry)
        {
            expiry = default(DateTimeOffset);
            if (String.IsNullOrEmpty(value) || !Regex.IsMatch(value,
                @"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?(?:Z|[+-]\d{2}:\d{2})\z")) return false;
            return DateTimeOffset.TryParseExact(value, new string[] {
                "yyyy-MM-dd'T'HH:mm:ss'Z'", "yyyy-MM-dd'T'HH:mm:ss.FFFFFFF'Z'",
                "yyyy-MM-dd'T'HH:mm:sszzz", "yyyy-MM-dd'T'HH:mm:ss.FFFFFFFzzz"
            }, System.Globalization.CultureInfo.InvariantCulture,
                System.Globalization.DateTimeStyles.AssumeUniversal | System.Globalization.DateTimeStyles.AdjustToUniversal, out expiry);
        }
        public static bool ValidMobileUrl(string value)
        {
            if (String.IsNullOrWhiteSpace(value) || value.Length > 32768 || LauncherConfig.ContainsControl(value)) return false;
            Uri uri;
            return Uri.TryCreate(value, UriKind.Absolute, out uri) && uri.Scheme == "orca" &&
                uri.Host == "pair" && uri.UserInfo.Length == 0 && uri.Port == -1 &&
                (uri.AbsolutePath == "" || uri.AbsolutePath == "/") &&
                (Regex.IsMatch(uri.Query, @"(?:\?|&)code=[^&]+(?:&|$)") || uri.Fragment.Length > 1);
        }

        // Strictly validates a PNG (signature, sane dimensions, decodes as PNG)
        // and returns its bytes. Everything else is refused.
        public static byte[] ValidPng(string base64)
        {
            if (String.IsNullOrEmpty(base64) || base64.Length > 2800000) throw new SafeFailure("二维码无效，请重新生成。");
            const string prefix = "data:image/png;base64,";
            if (base64.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) base64 = base64.Substring(prefix.Length);
            try
            {
                byte[] bytes = Convert.FromBase64String(base64);
                byte[] png = new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 };
                if (bytes.Length < 24 || bytes.Length > 2 * 1024 * 1024) throw new FormatException();
                for (int i = 0; i < png.Length; i++) if (bytes[i] != png[i]) throw new FormatException();
                int width = (bytes[16] << 24) | (bytes[17] << 16) | (bytes[18] << 8) | bytes[19];
                int height = (bytes[20] << 24) | (bytes[21] << 16) | (bytes[22] << 8) | bytes[23];
                if (width < 16 || height < 16 || width > 2048 || height > 2048) throw new FormatException();
                using (MemoryStream stream = new MemoryStream(bytes))
                using (Image decoded = Image.FromStream(stream, true, true))
                    if (decoded.RawFormat.Guid != ImageFormat.Png.Guid) throw new FormatException();
                return bytes;
            }
            catch { throw new SafeFailure("二维码无法显示，请重新生成。"); }
        }
        public static string PngDataUrl(string base64) { return "data:image/png;base64," + Convert.ToBase64String(ValidPng(base64)); }
    }
}
