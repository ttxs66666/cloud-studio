using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    // Nickname and avatar of the signed-in account:
    //   GET / PATCH {instance origin}/_access/account-profile, Bearer <access token>
    // The page crops and scales the avatar to a PNG data URL (≤256×256, ≤64 KiB);
    // native code checks the same rules again before sending.
    internal sealed class AccountProfileClient : IDisposable
    {
        public const string Path = "/_access/account-profile";
        public const int MaxAvatarBytes = 64 * 1024;
        private const string PngPrefix = "data:image/png;base64,";
        private const int MaxBody = 512 * 1024;
        private readonly HttpClient client;

        public AccountProfileClient(HttpMessageHandler handler = null)
        {
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(15);
        }

        public Task<object> GetAsync(LauncherConfig config, CancellationToken cancellation)
        { return Send(config, HttpMethod.Get, null, cancellation); }

        // Only the fields being changed are sent; avatarDataUrl = null clears the avatar.
        public Task<object> UpdateAsync(LauncherConfig config, bool setName, string displayName, bool setAvatar, string avatarDataUrl, CancellationToken cancellation)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            if (setName)
            {
                string name = ValidName(displayName);
                if (name == null) throw new SafeFailure("昵称需要 1～64 个字，不能包含换行或特殊控制字符。");
                body["displayName"] = name;
            }
            if (setAvatar)
            {
                if (avatarDataUrl != null && !ValidAvatar(avatarDataUrl)) throw new SafeFailure("头像需要是 256×256 以内、64 KB 以内的 PNG 图片。");
                body["avatarDataUrl"] = avatarDataUrl;
            }
            if (body.Count == 0) throw new SafeFailure("没有需要保存的修改。");
            return Send(config, new HttpMethod("PATCH"), Json.Write(body), cancellation);
        }

        private async Task<object> Send(LauncherConfig config, HttpMethod method, string json, CancellationToken cancellation)
        {
            using (HttpRequestMessage request = new HttpRequestMessage(method, config.baseUrl + Path))
            {
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.invite);
                request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
                request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
                if (json != null) request.Content = new StringContent(json, Encoding.UTF8, "application/json");
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation))
                {
                    int status = (int)response.StatusCode;
                    if (status == 404 || status == 405 || status == 501) throw new SafeFailure("服务器暂不支持修改资料。");
                    if (status == 401) throw new SafeFailure("登录凭据正在更新，请稍后再试。");
                    if (status == 403) throw new SafeFailure("服务器拒绝了这次修改。");
                    if (status == 413) throw new SafeFailure("头像太大，请换一张图片。");
                    if (status == 400) throw new SafeFailure("昵称或头像不符合要求，请修改后再试。");
                    if (status != 200) throw new SafeFailure("资料暂时无法保存，请稍后再试。");
                    string body;
                    using (Stream source = await response.Content.ReadAsStreamAsync())
                    using (MemoryStream buffer = new MemoryStream())
                    {
                        byte[] block = new byte[8192]; int count;
                        while ((count = await source.ReadAsync(block, 0, block.Length, cancellation)) > 0)
                        {
                            if (buffer.Length + count > MaxBody) throw new SafeFailure("服务器返回的资料无法识别。");
                            buffer.Write(block, 0, count);
                        }
                        body = Encoding.UTF8.GetString(buffer.ToArray());
                    }
                    object result = Parse(body);
                    if (result == null) throw new SafeFailure("服务器返回的资料无法识别。");
                    return result;
                }
            }
        }

        internal static object Parse(string body)
        {
            Dictionary<string, object> root;
            try { root = Json.Read<Dictionary<string, object>>(body); }
            catch { return null; }
            object ok, name, avatar, updated;
            if (root == null || !root.TryGetValue("ok", out ok) || !(ok is bool) || !(bool)ok) return null;
            root.TryGetValue("displayName", out name);
            root.TryGetValue("avatarDataUrl", out avatar);
            root.TryGetValue("updatedAt", out updated);
            string avatarText = avatar as string;
            return new
            {
                displayName = ValidName(name as string) ?? "",
                canViewInstanceInventory = root.ContainsKey("canViewInstanceInventory") && root["canViewInstanceInventory"] is bool && (bool)root["canViewInstanceInventory"],
                avatarDataUrl = avatarText != null && ValidAvatar(avatarText) ? avatarText : null,
                updatedAt = ServerStatusClient.Number(updated, 0, 1e14)
            };
        }

        // NFC, trimmed, 1–64 code points; no control characters, line/paragraph
        // separators, unpaired surrogates or bidirectional controls (the server's rules).
        internal static string ValidName(string value)
        {
            if (value == null) return null;
            string name;
            try { name = value.Normalize(NormalizationForm.FormC).Trim(); }
            catch (ArgumentException) { return null; } // unpaired surrogates cannot be normalized
            int count = 0;
            for (int i = 0; i < name.Length; i++)
            {
                char c = name[i];
                if (Char.IsControl(c) || c == '\u2028' || c == '\u2029' || c == '\u200E' || c == '\u200F' || c == '\u061C' ||
                    (c >= '\u202A' && c <= '\u202E') || (c >= '\u2066' && c <= '\u2069')) return null;
                if (Char.IsHighSurrogate(c))
                {
                    if (i + 1 >= name.Length || !Char.IsLowSurrogate(name[i + 1])) return null;
                    i++;
                }
                else if (Char.IsLowSurrogate(c)) return null;
                count++;
            }
            return count >= 1 && count <= 64 ? name : null;
        }

        internal static bool ValidAvatar(string dataUrl)
        {
            if (dataUrl == null || !dataUrl.StartsWith(PngPrefix, StringComparison.Ordinal) ||
                dataUrl.Length > PngPrefix.Length + (MaxAvatarBytes + 2) / 3 * 4) return false;
            byte[] png;
            try { png = Convert.FromBase64String(dataUrl.Substring(PngPrefix.Length)); }
            catch (FormatException) { return false; }
            if (png.Length < 33 || png.Length > MaxAvatarBytes) return false;
            byte[] signature = { 137, 80, 78, 71, 13, 10, 26, 10 };
            for (int i = 0; i < signature.Length; i++) if (png[i] != signature[i]) return false;
            if (png[12] != (byte)'I' || png[13] != (byte)'H' || png[14] != (byte)'D' || png[15] != (byte)'R') return false;
            int width = (png[16] << 24) | (png[17] << 16) | (png[18] << 8) | png[19];
            int height = (png[20] << 24) | (png[21] << 16) | (png[22] << 8) | png[23];
            return width >= 1 && width <= 256 && height >= 1 && height <= 256;
        }

        public void Dispose() { client.Dispose(); }
    }
}
