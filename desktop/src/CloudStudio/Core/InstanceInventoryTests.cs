using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal static class InstanceInventoryTests
    {
        private const string Valid = "{\"updatedAt\":1795000000000,\"instances\":[{\"id\":\"orca\",\"name\":\"个人工作台\",\"kind\":\"orca\",\"isolation\":\"shared\",\"accessToken\":\"secret-instance-token\"}],\"agents\":[{\"id\":\"agent-1\",\"name\":\"同一助手\",\"provider\":\"codex\",\"instanceIds\":[\"orca\",\"t3\"],\"environment\":{\"secret\":\"never-show\"}}],\"devices\":[{\"id\":\"device-1\",\"name\":\"同一设备\",\"connections\":[{\"instanceId\":\"orca\",\"online\":true},{\"instanceId\":\"t3\",\"online\":false}],\"token\":\"secret-device-token\"}],\"credentials\":\"secret-root-token\"}";

        private sealed class Handler : HttpMessageHandler
        {
            public int Calls;
            public string Url, Auth, Method;
            public bool NoStore;
            public int Status = 200;
            public string Body = Valid, Media = "application/json";
            public Func<Task> BeforeReply;
            protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellation)
            {
                Calls++; Url = request.RequestUri.AbsoluteUri; Auth = request.Headers.Authorization.ToString(); Method = request.Method.Method;
                NoStore = request.Headers.CacheControl.NoCache && request.Headers.CacheControl.NoStore;
                if (BeforeReply != null) await BeforeReply();
                return new HttpResponseMessage((HttpStatusCode)Status) { Content = new StringContent(Body, Encoding.UTF8, Media) };
            }
        }
        private static TenantProfile Profile()
        {
            return new TenantProfile { accountId = "same-main-account", instanceId = "personal", origin = "https://account-origin.example.test",
                accessToken = "offline-inventory-token-123456", accessExpiresAt = DateTimeOffset.UtcNow.AddHours(1).ToString("O"), canViewInstanceInventory = true };
        }
        private static void Check(bool value, string name, List<string> passed)
        { if (!value) throw new InvalidOperationException(name); passed.Add(name); }
        private static async Task<string> Failure(Func<Task<InstanceInventorySnapshot>> action)
        {
            try { await action(); return ""; }
            catch (SafeFailure failure) { return failure.Message; }
        }
        public static void Run(List<string> passed) { RunAsync(passed).GetAwaiter().GetResult(); }
        private static async Task RunAsync(List<string> passed)
        {
            Check(!Json.Read<TenantProfile>("{}").canViewInstanceInventory &&
                !Json.Read<TenantProfile>("{\"canViewInstanceInventory\":false}").canViewInstanceInventory &&
                Json.Read<TenantProfile>("{\"canViewInstanceInventory\":true}").canViewInstanceInventory,
                "inventory-capability-opt-in-and-legacy-denied", passed);
            string projection = Json.Write(InstanceInventoryClient.Parse(Valid));
            Check(!InstanceInventoryClient.Parse(Valid).canCreateIsolatedInstance &&
                !InstanceInventoryClient.Parse(Valid.Replace("{\"updatedAt\"", "{\"canCreateIsolatedInstance\":\"true\",\"updatedAt\"")).canCreateIsolatedInstance &&
                InstanceInventoryClient.Parse(Valid.Replace("{\"updatedAt\"", "{\"canCreateIsolatedInstance\":true,\"updatedAt\"")).canCreateIsolatedInstance,
                "inventory-creation-capability-only-explicit-boolean-true", passed);
            Check(projection.Contains("\"updatedAt\":1795000000000") && projection.Contains("\"instanceIds\":[\"orca\",\"t3\"]") &&
                projection.Contains("\"online\":false") && !projection.Contains("secret") && !projection.Contains("token") && !projection.Contains("environment"),
                "inventory-projects-only-safe-fields-preserves-associations", passed);
            Check(Json.Write(InstanceInventoryClient.Parse(Valid.Replace("{\"updatedAt\"", "{\"ok\":true,\"updatedAt\""))) == projection,
                "inventory-accepts-envelope-and-direct-contract", passed);
            foreach (string invalid in new[] { "{}", "[]", "<html>secret</html>", Valid.Replace("1795000000000", "\"1795000000000\""),
                Valid.Replace("1795000000000", "1795000000000.5"), Valid.Replace("1795000000000", "1e15"),
                Valid.Replace("\"online\":true", "\"online\":\"true\""), Valid.Replace("\"instanceIds\":[\"orca\",\"t3\"]", "\"instanceIds\":null"),
                Valid.Replace("\"shared\"", "false"), Valid.Replace("\"orca\",\"name\"", "\"orca\\n\",\"name\""),
                Valid.Replace("{\"updatedAt\"", "{\"ok\":false,\"updatedAt\"") })
            {
                bool rejected = false; try { InstanceInventoryClient.Parse(invalid); } catch (SafeFailure failure) { rejected = !failure.Message.Contains("secret"); }
                Check(rejected, "inventory-malformed-data-rejected-" + passed.Count, passed);
            }
            Handler handler = new Handler();
            using (InstanceInventoryClient client = new InstanceInventoryClient(handler))
            {
                InstanceInventorySnapshot reply = await client.GetAsync(Profile(), () => true, CancellationToken.None);
                Check(handler.Url == "https://account-origin.example.test" + InstanceInventoryClient.Path && handler.Method == "GET" &&
                    handler.Auth == "Bearer offline-inventory-token-123456" && handler.NoStore && Json.Write(reply) == projection,
                    "inventory-fixed-authenticated-origin-get-with-no-store", passed);
                TenantProfile denied = Profile(); denied.canViewInstanceInventory = false;
                int calls = handler.Calls;
                string error = await Failure(() => client.GetAsync(denied, () => true, CancellationToken.None));
                Check(error.Contains("权限") && handler.Calls == calls, "inventory-denied-account-never-sends-request", passed);
                error = await Failure(() => client.GetAsync(Profile(), () => false, CancellationToken.None));
                Check(error.Contains("变化") && handler.Calls == calls, "inventory-stale-account-never-sends-request", passed);
            }
            foreach (int status in new[] { 401, 403, 404, 405, 501, 429, 302, 500 })
            {
                handler = new Handler { Status = status, Body = "secret-upstream-error" };
                using (InstanceInventoryClient client = new InstanceInventoryClient(handler))
                {
                    string error = await Failure(() => client.GetAsync(Profile(), () => true, CancellationToken.None));
                    Check(error.Length > 0 && !error.Contains("secret"), "inventory-safe-http-error-" + status, passed);
                }
            }
            handler = new Handler { Body = new string('x', InstanceInventoryClient.MaxBody + 1) };
            using (InstanceInventoryClient client = new InstanceInventoryClient(handler))
                Check((await Failure(() => client.GetAsync(Profile(), () => true, CancellationToken.None))).Contains("无法识别"),
                    "inventory-body-size-bounded", passed);
            handler = new Handler { Media = "text/html", Body = "<html>secret</html>" };
            using (InstanceInventoryClient client = new InstanceInventoryClient(handler))
                Check((await Failure(() => client.GetAsync(Profile(), () => true, CancellationToken.None))).Contains("暂不支持"),
                    "inventory-legacy-html-fallback-safe", passed);

            // A handler that ignores cancellation still cannot deliver an old
            // account's payload after logout, switching account or revocation.
            foreach (bool cancel in new[] { false, true })
            {
                TaskCompletionSource<bool> waiting = new TaskCompletionSource<bool>(), complete = new TaskCompletionSource<bool>();
                bool current = true;
                handler = new Handler { BeforeReply = async () => { waiting.SetResult(true); await complete.Task; } };
                using (CancellationTokenSource lifetime = new CancellationTokenSource())
                using (InstanceInventoryClient client = new InstanceInventoryClient(handler))
                {
                    Task<InstanceInventorySnapshot> pending = client.GetAsync(Profile(), () => current, lifetime.Token);
                    await waiting.Task;
                    if (cancel) lifetime.Cancel(); else current = false;
                    complete.SetResult(true);
                    bool rejected = false;
                    try { await pending; }
                    catch (OperationCanceledException) { rejected = cancel; }
                    catch (SafeFailure failure) { rejected = !cancel && failure.Message.Contains("变化"); }
                    Check(rejected, cancel ? "inventory-cancelled-lifetime-drops-inflight-reply" : "inventory-account-switch-or-revocation-drops-inflight-reply", passed);
                }
            }
        }
    }
}
