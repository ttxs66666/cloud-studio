using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class InstanceInventorySnapshot
    {
        public long updatedAt { get; set; }
        public object[] instances { get; set; }
        public object[] agents { get; set; }
        public object[] devices { get; set; }
        public bool canCreateIsolatedInstance { get; set; }
    }

    // Read-only account inventory. Only the authenticated profile chooses the
    // origin and credentials; the page receives a freshly projected safe DTO.
    internal sealed class InstanceInventoryClient : IDisposable
    {
        public const string Path = "/_access/account-profile?view=instance-inventory";
        internal const int MaxBody = 1024 * 1024;
        private const string Invalid = "服务器返回的实例清单无法识别。";
        private readonly HttpClient client;

        public InstanceInventoryClient(HttpMessageHandler handler = null)
        {
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(15);
        }

        public async Task<InstanceInventorySnapshot> GetAsync(TenantProfile profile, Func<bool> stillAuthorized, CancellationToken cancellation)
        {
            if (profile == null || !profile.canViewInstanceInventory) throw new SafeFailure("此账号没有查看实例清单的权限。");
            EnsureCurrent(stillAuthorized, cancellation);
            LauncherConfig config = profile.Configuration();
            using (HttpRequestMessage request = new HttpRequestMessage(HttpMethod.Get, config.baseUrl + Path))
            {
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.invite);
                request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
                request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation))
                {
                    EnsureCurrent(stillAuthorized, cancellation);
                    int status = (int)response.StatusCode;
                    if (status == 401) throw new SafeFailure("登录凭据已失效，请重新登录后再查看实例清单。");
                    if (status == 403) throw new SafeFailure("此账号没有查看实例清单的权限。");
                    if (status == 404 || status == 405 || status == 501) throw new SafeFailure("服务器暂不支持查看实例清单。");
                    if (status == 429) throw new SafeFailure("查看较频繁，请稍后再试。");
                    if (status != 200) throw new SafeFailure("实例清单暂时无法获取，请稍后重试。");
                    string media = response.Content.Headers.ContentType == null ? "" : response.Content.Headers.ContentType.MediaType ?? "";
                    if (!media.EndsWith("json", StringComparison.OrdinalIgnoreCase)) throw new SafeFailure("服务器暂不支持查看实例清单。");
                    if (response.Content.Headers.ContentLength.GetValueOrDefault() > MaxBody) throw new SafeFailure(Invalid);
                    string body;
                    using (Stream source = await response.Content.ReadAsStreamAsync())
                    using (MemoryStream buffer = new MemoryStream())
                    {
                        byte[] block = new byte[8192]; int count;
                        while ((count = await source.ReadAsync(block, 0, block.Length, cancellation)) > 0)
                        {
                            if (buffer.Length + count > MaxBody) throw new SafeFailure(Invalid);
                            buffer.Write(block, 0, count);
                        }
                        body = Encoding.UTF8.GetString(buffer.ToArray());
                    }
                    InstanceInventorySnapshot result = Parse(body);
                    EnsureCurrent(stillAuthorized, cancellation);
                    return result;
                }
            }
        }

        private static void EnsureCurrent(Func<bool> current, CancellationToken cancellation)
        {
            cancellation.ThrowIfCancellationRequested();
            if (current == null || !current()) throw new SafeFailure("账号或权限已变化，请重新操作。");
        }

        internal static InstanceInventorySnapshot Parse(string body)
        {
            Dictionary<string, object> root;
            try { root = Json.Read<Dictionary<string, object>>(body); }
            catch { throw new SafeFailure(Invalid); }
            object ok = Field(root, "ok");
            if (root == null || (root.ContainsKey("ok") && (!(ok is bool) || !(bool)ok))) throw new SafeFailure(Invalid);
            object timestamp = Field(root, "updatedAt");
            double? updated = ServerStatusClient.Number(timestamp, 0, 1e14);
            if (!updated.HasValue || updated.Value <= 0 || updated.Value >= 1e14 || updated.Value != Math.Truncate(updated.Value)) throw new SafeFailure(Invalid);
            List<object> instances = new List<object>(), agents = new List<object>(), devices = new List<object>();
            foreach (object item in Items(Field(root, "instances"), 2048))
            {
                Dictionary<string, object> entry = Map(item);
                bool managed = Field(entry, "managed") is bool m && m;
                string serviceState = Field(entry, "serviceState") is string ss && ss.Length <= 32 && !LauncherConfig.ContainsControl(ss) ? ss : "";
                instances.Add(new
                {
                    id = Text(entry, "id", 128, true),
                    name = Text(entry, "name", 256),
                    kind = Text(entry, "kind", 64),
                    isolation = Text(entry, "isolation", 128),
                    managed = managed,
                    serviceState = serviceState
                });
            }
            foreach (object item in Items(Field(root, "agents"), 8192))
            {
                Dictionary<string, object> entry = Map(item);
                List<string> instanceIds = new List<string>();
                foreach (object id in Items(Field(entry, "instanceIds"), 2048)) instanceIds.Add(TextValue(id, 128, true));
                agents.Add(new { id = Text(entry, "id", 128, true), name = Text(entry, "name", 256),
                    provider = Text(entry, "provider", 80), instanceIds = instanceIds.ToArray() });
            }
            foreach (object item in Items(Field(root, "devices"), 8192))
            {
                Dictionary<string, object> entry = Map(item);
                List<object> connections = new List<object>();
                foreach (object link in Items(Field(entry, "connections"), 2048))
                {
                    Dictionary<string, object> connection = Map(link);
                    object online = Field(connection, "online");
                    if (!(online is bool)) throw new SafeFailure(Invalid);
                    connections.Add(new { instanceId = Text(connection, "instanceId", 128, true), online = (bool)online });
                }
                devices.Add(new { id = Text(entry, "id", 128, true), name = Text(entry, "name", 256), connections = connections.ToArray() });
            }
            return new InstanceInventorySnapshot
            {
                updatedAt = (long)updated.Value, instances = instances.ToArray(), agents = agents.ToArray(), devices = devices.ToArray(),
                canCreateIsolatedInstance = Field(root, "canCreateIsolatedInstance") is bool capability && capability
            };
        }

        private static object Field(Dictionary<string, object> map, string key)
        { object value; return map != null && map.TryGetValue(key, out value) ? value : null; }
        private static Dictionary<string, object> Map(object value)
        { return value as Dictionary<string, object> ?? throw new SafeFailure(Invalid); }
        private static IList Items(object value, int maximum)
        {
            IList items = value as IList;
            if (items == null || items.Count > maximum) throw new SafeFailure(Invalid);
            return items;
        }
        private static string Text(Dictionary<string, object> map, string key, int maximum, bool required = false)
        { return TextValue(Field(map, key), maximum, required); }
        private static string TextValue(object value, int maximum, bool required)
        {
            string text = value as string;
            if (text == null || text.Length > maximum || (required && String.IsNullOrWhiteSpace(text)) || LauncherConfig.ContainsControl(text))
                throw new SafeFailure(Invalid);
            return text;
        }

        public void Dispose() { client.Dispose(); }
    }
}
