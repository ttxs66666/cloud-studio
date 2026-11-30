using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    // Load of the cloud server (CPU, memory, disk, bandwidth) for the status panel.
    //   GET {instance origin}/_access/server-status[?history=full | ?since=<unix ms>]
    //   Authorization: Bearer <the account's short-lived access token>
    // The server side is described in docs\server-status-api.md. Only known numeric
    // fields and a short host name reach the page; the token never does.
    internal sealed class ServerStatusClient : IDisposable
    {
        public const string Path = "/_access/server-status";
        private const int MaxBody = 256 * 1024;
        private const int MaxPoints = 400;
        private readonly HttpClient client;
        private readonly SemaphoreSlim gate = new SemaphoreSlim(1, 1);
        private object cached;
        private string cachedKey;
        private DateTime cachedAt = DateTime.MinValue;

        public ServerStatusClient(HttpMessageHandler handler = null)
        {
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(6);
        }

        public async Task<object> FetchAsync(LauncherConfig config, string history, long since, CancellationToken cancellation)
        {
            string query = history == "full" ? "?history=full" : since > 0 ? "?since=" + since.ToString(CultureInfo.InvariantCulture) : "";
            // Several page timers may ask at once; one request per 1.5 s is plenty.
            string key = config.baseUrl + "|" + config.invite + "|" + query;
            await gate.WaitAsync(cancellation);
            try
            {
                if (cached != null && key == cachedKey && (DateTime.UtcNow - cachedAt).TotalMilliseconds < 1500) return cached;
                object result = await FetchCore(config, query, cancellation);
                cached = result; cachedKey = key; cachedAt = DateTime.UtcNow;
                return result;
            }
            finally { gate.Release(); }
        }

        private async Task<object> FetchCore(LauncherConfig config, string query, CancellationToken cancellation)
        {
            Stopwatch watch = Stopwatch.StartNew();
            using (HttpRequestMessage request = new HttpRequestMessage(HttpMethod.Get, config.baseUrl + Path + query))
            {
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.invite);
                request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
                request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
                HttpResponseMessage response;
                try { response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation); }
                catch (HttpRequestException) { return State("error", "暂时无法连接服务器。"); }
                catch (TaskCanceledException) when (!cancellation.IsCancellationRequested) { return State("error", "服务器响应超时。"); }
                using (response)
                {
                    int status = (int)response.StatusCode;
                    // Not deployed yet (or an older server): the panel shows its outline.
                    if (status == 404 || status == 405 || status == 501) return State("unsupported", "");
                    if (status == 403) return State("forbidden", "");
                    // Credentials refresh on their own; before the endpoint exists a server may
                    // also answer unknown paths with 401. The page decides how to show it.
                    if (status == 401) return State("unauthorized", "");
                    if (status != 200) return State("error", "服务器暂时无法提供状态信息。");
                    string media = response.Content.Headers.ContentType == null ? "" : response.Content.Headers.ContentType.MediaType ?? "";
                    // A catch-all web route answering with a page means the endpoint is not there.
                    if (!media.EndsWith("json", StringComparison.OrdinalIgnoreCase)) return State("unsupported", "");
                    string body = await ReadLimited(response, cancellation);
                    double rtt = Math.Round(watch.Elapsed.TotalMilliseconds);
                    object sample; object history;
                    if (body == null || !TryParse(body, out sample, out history)) return State("error", "服务器状态信息无法识别。");
                    return new { state = "ok", error = "", rttMs = rtt, sample = sample, history = history };
                }
            }
        }

        private static object State(string state, string error) { return new { state = state, error = error }; }

        private static async Task<string> ReadLimited(HttpResponseMessage response, CancellationToken cancellation)
        {
            using (Stream source = await response.Content.ReadAsStreamAsync())
            using (MemoryStream buffer = new MemoryStream())
            {
                byte[] block = new byte[8192]; int count;
                while ((count = await source.ReadAsync(block, 0, block.Length, cancellation)) > 0)
                {
                    if (buffer.Length + count > MaxBody) return null;
                    buffer.Write(block, 0, count);
                }
                return Encoding.UTF8.GetString(buffer.ToArray());
            }
        }

        // Rebuilds the reply from known fields only; numbers are range-checked.
        internal static bool TryParse(string body, out object sample, out object history)
        {
            sample = null; history = null;
            Dictionary<string, object> root;
            try { root = Json.Read<Dictionary<string, object>>(body); }
            catch { return false; }
            if (root == null || !(Get(root, "ok") is bool) || !(bool)Get(root, "ok")) return false;
            double? sampledAt = Number(Get(root, "sampledAt"), 0, 1e14);
            if (sampledAt == null) return false;
            Dictionary<string, object> host = Get(root, "host") as Dictionary<string, object>;
            Dictionary<string, object> cpu = Get(root, "cpu") as Dictionary<string, object>;
            Dictionary<string, object> memory = Get(root, "memory") as Dictionary<string, object>;
            Dictionary<string, object> disk = Get(root, "disk") as Dictionary<string, object>;
            Dictionary<string, object> network = Get(root, "network") as Dictionary<string, object>;
            Dictionary<string, object> proxy = Get(root, "proxyProtection") as Dictionary<string, object>;
            const double bytes = 1e16, rate = 1e12;
            string proxyState = proxy == null ? null : Get(proxy, "state") as string;
            sample = new
            {
                sampledAt = sampledAt.Value,
                host = host == null ? null : new { name = Name(Get(host, "name")), uptimeSec = Number(Get(host, "uptimeSec"), 0, 1e10) },
                cpu = cpu == null ? null : new
                {
                    percent = Number(Get(cpu, "percent"), 0, 100), cores = Number(Get(cpu, "cores"), 1, 4096),
                    load1 = Number(Get(cpu, "load1"), 0, 1e5), load5 = Number(Get(cpu, "load5"), 0, 1e5), load15 = Number(Get(cpu, "load15"), 0, 1e5)
                },
                memory = memory == null ? null : new
                {
                    totalBytes = Number(Get(memory, "totalBytes"), 0, bytes), usedBytes = Number(Get(memory, "usedBytes"), 0, bytes),
                    availableBytes = Number(Get(memory, "availableBytes"), 0, bytes), cachedBytes = Number(Get(memory, "cachedBytes"), 0, bytes),
                    swapTotalBytes = Number(Get(memory, "swapTotalBytes"), 0, bytes), swapUsedBytes = Number(Get(memory, "swapUsedBytes"), 0, bytes)
                },
                disk = disk == null ? null : new { totalBytes = Number(Get(disk, "totalBytes"), 0, bytes), usedBytes = Number(Get(disk, "usedBytes"), 0, bytes) },
                network = network == null ? null : new
                {
                    rxBytesPerSec = Number(Get(network, "rxBytesPerSec"), 0, rate), txBytesPerSec = Number(Get(network, "txBytesPerSec"), 0, rate),
                    rxCapacityBitsPerSec = Number(Get(network, "rxCapacityBitsPerSec"), 0, rate * 8), txCapacityBitsPerSec = Number(Get(network, "txCapacityBitsPerSec"), 0, rate * 8)
                },
                // Optional monitoring of the proxy protection components (proxy-status-api-addendum.md).
                // null stays null: "not verified" must never read as healthy.
                proxyProtection = proxy == null ? null : new
                {
                    enabled = (Get(proxy, "enabled") as bool?) ?? false,
                    checkedAt = Number(Get(proxy, "checkedAt"), 0, 1e14),
                    state = proxyState == "local_ready" || proxyState == "degraded" ? proxyState : "unknown",
                    componentsReady = Get(proxy, "componentsReady") as bool?,
                    egressReachable = Get(proxy, "egressReachable") as bool?,
                    kernelProtectionVerified = Get(proxy, "kernelProtectionVerified") as bool?
                }
            };
            Dictionary<string, object> h = Get(root, "history") as Dictionary<string, object>;
            IList points = h == null ? null : Get(h, "points") as IList;
            if (points != null)
            {
                List<double?[]> clean = new List<double?[]>();
                double last = 0;
                for (int i = Math.Max(0, points.Count - MaxPoints); i < points.Count; i++)
                {
                    IList p = points[i] as IList;
                    if (p == null || p.Count < 5) continue;
                    double? t = Number(p[0], 0, 1e14);
                    if (t == null || t.Value <= last) continue;
                    last = t.Value;
                    clean.Add(new double?[] { t, Number(p[1], 0, 100), Number(p[2], 0, bytes), Number(p[3], 0, rate), Number(p[4], 0, rate) });
                }
                history = new { intervalSec = Number(Get(h, "intervalSec"), 0.5, 3600) ?? 2, points = clean.ToArray() };
            }
            return true;
        }

        private static object Get(Dictionary<string, object> map, string key)
        { object value; return map != null && map.TryGetValue(key, out value) ? value : null; }

        internal static double? Number(object value, double min, double max)
        {
            double number;
            if (value is int) number = (int)value;
            else if (value is long) number = (long)value;
            else if (value is decimal) number = (double)(decimal)value;
            else if (value is double) number = (double)value;
            else return null;
            if (double.IsNaN(number) || double.IsInfinity(number)) return null;
            return Math.Max(min, Math.Min(max, number));
        }

        private static string Name(object value)
        {
            string text = value as string;
            if (String.IsNullOrWhiteSpace(text)) return "";
            StringBuilder clean = new StringBuilder();
            foreach (char c in text.Trim()) if (!Char.IsControl(c)) clean.Append(c);
            return clean.Length > 64 ? clean.ToString(0, 64) : clean.ToString();
        }

        public void Dispose() { client.Dispose(); gate.Dispose(); }
    }
}
