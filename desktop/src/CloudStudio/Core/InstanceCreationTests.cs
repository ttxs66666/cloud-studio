using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal static class InstanceCreationTests
    {
        private const string Id = "0123456789abcdef0123456789abcdef";
        private const string User = "i-0123456789abcdef01234567";
        private const string Password = "offline-test-only-password";
        private const string Preview = "{\"name\":\"隔离工位\",\"existingTemplateChecks\":{\"diskHeadroom\":true,\"memoryHeadroom\":false,\"templateFiles\":true,\"exitGuard\":true,\"egressSocket\":true,\"accountGateway\":true,\"extra\":\"never-return\"},\"volumeBytes\":8589934592,\"memoryLimitBytes\":2147483648,\"diskFreeBytes\":26423525509,\"memoryAvailableBytes\":1059098368}";
        private const string Job = "{\"operationId\":\"" + Id + "\",\"instanceId\":\"" + User + "-orca\",\"username\":\"" + User + "\",\"name\":\"隔离工位\",\"state\":\"queued\",\"failureCode\":\"\",\"secret\":\"never-return\"}";

        private sealed class Handler : HttpMessageHandler
        {
            internal int Calls;
            internal HttpStatusCode Status = HttpStatusCode.OK;
            internal string Reply = Job, Url, Method, Auth, Body;
            internal bool NoStore;
            internal Func<Task> BeforeReply;

            protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellation)
            {
                Calls++;
                Url = request.RequestUri.AbsoluteUri; Method = request.Method.Method; Auth = request.Headers.Authorization.ToString();
                NoStore = request.Headers.CacheControl.NoCache && request.Headers.CacheControl.NoStore;
                Body = await request.Content.ReadAsStringAsync();
                if (BeforeReply != null) await BeforeReply();
                return new HttpResponseMessage(Status) { Content = new StringContent(Reply, Encoding.UTF8, "application/json") };
            }
        }

        private static TenantProfile Profile(bool inventory = true)
        {
            return new TenantProfile { accountId = "offline-admin", instanceId = "personal", origin = "https://account-origin.example.test",
                accessToken = "offline-creation-token-123456", accessExpiresAt = DateTimeOffset.UtcNow.AddHours(1).ToString("O"), canViewInstanceInventory = inventory };
        }

        private static Dictionary<string, object> Request(string action, params (string Key, object Value)[] fields)
        {
            var parameters = new Dictionary<string, object>();
            foreach (var field in fields) parameters.Add(field.Key, field.Value);
            return new Dictionary<string, object> { ["action"] = action, ["params"] = parameters };
        }

        private static void Check(bool value, string name, List<string> passed)
        { if (!value) throw new InvalidOperationException(name); passed.Add(name); }

        private static async Task<string> Failure(Func<Task<object>> action)
        {
            try { await action(); return ""; }
            catch (SafeFailure error) { return error.Message; }
        }

        internal static void Run(List<string> passed) { RunAsync(passed).GetAwaiter().GetResult(); }

        private static async Task RunAsync(List<string> passed)
        {
            var handler = new Handler { Reply = Preview };
            using (var client = new InstanceCreationClient(handler))
            {
                async Task<string> Send(Dictionary<string, object> request)
                { return Json.Write(await client.SendAsync(Profile(), request, () => true, CancellationToken.None)); }

                string preview = await Send(Request("preview", ("name", " 隔离工位 ")));
                Check(handler.Method == "POST" && handler.Url == "https://account-origin.example.test" + InstanceCreationClient.Path &&
                    handler.Auth == "Bearer offline-creation-token-123456" && handler.NoStore &&
                    handler.Body == "{\"action\":\"preview\",\"params\":{\"name\":\"隔离工位\"}}" && preview.Contains("8589934592") &&
                    preview.Contains("\"memoryHeadroom\":false") && !preview.Contains("never-return"), "creation-preview-fixed-route-and-safe-projection", passed);
                handler.Reply = Job;
                var create = Request("create", ("name", "隔离工位"), ("requestId", Id), ("password", Password));
                string created = await Send(create);
                Check(handler.Body.Contains(Id) && handler.Body.Contains(Password) && created.Contains(User) &&
                    !created.Contains(Password) && !created.Contains("never-return"), "creation-password-only-sent-in-confirmed-post-body", passed);
                Check((await Send(Request("status", ("operationId", Id)))).Contains("\"queued\""), "creation-status-for-exact-operation", passed);
                handler.Reply = "{\"jobs\":[" + Job + "]}";
                string recent = await Send(Request("recent"));
                Check(recent.Contains("\"jobs\"") && recent.Contains(Id) && !recent.Contains("never-return"), "creation-recent-projects-job-summaries", passed);
                int calls = handler.Calls;
                foreach (var bad in new[] { Request("exec"), Request("recent", ("endpoint", "https://other.example")),
                    Request("preview", ("name", "x\u202dy")), Request("create", ("name", "隔离工位"), ("requestId", Id), ("password", "password\r\nshort")),
                    Request("create", ("name", "隔离工位"), ("requestId", "wrong-id"), ("password", Password)) })
                    Check((await Failure(() => client.SendAsync(Profile(), bad, () => true, CancellationToken.None))).Length > 0 && handler.Calls == calls,
                        "creation-invalid-arguments-denied-before-post-" + passed.Count, passed);
                Check((await Failure(() => client.SendAsync(Profile(false), create, () => true, CancellationToken.None))).Contains("权限") &&
                    (await Failure(() => client.SendAsync(Profile(), create, () => false, CancellationToken.None))).Contains("变化") && handler.Calls == calls,
                    "creation-denies-stale-or-unentitled-account-before-post", passed);
                handler.Status = HttpStatusCode.Conflict;
                handler.Reply = Password;
                string error = await Failure(() => client.SendAsync(Profile(), create, () => true, CancellationToken.None));
                Check(error.Contains("首次提交") && !error.Contains(Password), "creation-http-failure-never-echoes-request-password", passed);
                handler.Status = HttpStatusCode.OK;
                handler.Reply = Job.Replace(Id, new string('a', 32));
                Check((await Failure(() => client.SendAsync(Profile(), Request("status", ("operationId", Id)), () => true, CancellationToken.None))).Contains("无法识别"),
                    "creation-status-refuses-a-different-job", passed);

                var entered = new TaskCompletionSource<bool>();
                var release = new TaskCompletionSource<bool>();
                bool current = true;
                handler.Reply = Job;
                handler.BeforeReply = async () => { entered.SetResult(true); await release.Task; };
                Task<object> pending = client.SendAsync(Profile(), create, () => current, CancellationToken.None);
                await entered.Task;
                current = false;
                release.SetResult(true);
                Check((await Failure(() => pending)).Contains("变化"), "creation-switch-account-discards-inflight-result", passed);

                // T3 preview + lifecycle start/stop/destroy
                handler.BeforeReply = null;
                handler.Reply = Preview.Replace("{\"name\"", "{\"kind\":\"t3\",\"name\"");
                string t3Preview = await Send(Request("preview", ("name", "隔离工位"), ("kind", "t3")));
                Check(t3Preview.Contains("\"kind\":\"t3\""), "creation-t3-preview-accepted", passed);
                handler.Reply = "{\"instanceId\":\"" + User + "-t3\",\"action\":\"stop\",\"serviceState\":\"inactive\"}";
                string stopped = await Send(Request("stop", ("instanceId", User + "-t3")));
                Check(stopped.Contains("\"inactive\""), "creation-lifecycle-stop-managed-instance", passed);
                Check((await Failure(() => client.SendAsync(Profile(), Request("destroy", ("instanceId", "primary-orca")), () => true, CancellationToken.None))).Contains("隔离"),
                    "creation-lifecycle-rejects-unmanaged-primary", passed);
            }
        }
    }
}
