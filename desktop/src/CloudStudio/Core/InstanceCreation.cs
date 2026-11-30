using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class InstanceCreationClient : IDisposable
    {
        internal const string Path = "/_access/account-profile?view=instance-creation";
        private const int MaxBody = 65536;
        private const string Invalid = "服务器返回的创建结果无法识别，请刷新进度。";
        private static readonly Regex HexId = new Regex(@"\A[0-9a-f]{32}\z", RegexOptions.CultureInvariant);
        private static readonly Regex Username = new Regex(@"\Ai-[0-9a-f]{24}\z", RegexOptions.CultureInvariant);
        private static readonly Regex ManagedInstanceId = new Regex(@"\Ai-[0-9a-f]{24}-(orca|t3)\z", RegexOptions.CultureInvariant);
        private static readonly Regex FailureCode = new Regex(@"\A[a-z][a-z0-9_]{0,63}\z", RegexOptions.CultureInvariant);
        private static readonly HashSet<string> States = new HashSet<string>(StringComparer.Ordinal)
            { "pending_confirmation", "queued", "running", "succeeded", "failed", "destroyed" };
        private static readonly HashSet<string> LifecycleActions = new HashSet<string>(StringComparer.Ordinal)
            { "start", "stop", "restart", "destroy" };
        private readonly HttpClient client;

        internal InstanceCreationClient(HttpMessageHandler handler = null)
        {
            client = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false });
            client.Timeout = TimeSpan.FromSeconds(15);
        }

        internal async Task<object> SendAsync(TenantProfile profile, Dictionary<string, object> arguments,
            Func<bool> current, CancellationToken cancellation)
        {
            if (profile == null || !profile.canViewInstanceInventory)
                throw new SafeFailure("此账号没有创建隔离实例的权限。");
            EnsureCurrent(current, cancellation);
            string action = Field(arguments, "action") as string;
            if (arguments == null || arguments.Count != 2 || !(Field(arguments, "params") is Dictionary<string, object> parameters))
                throw new SafeFailure("创建请求参数无效。");
            object validated = Validate(action, parameters);
            LauncherConfig config = profile.Configuration();
            using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation))
            using (var request = new HttpRequestMessage(HttpMethod.Post, config.baseUrl + Path))
            {
                deadline.CancelAfter(TimeSpan.FromSeconds(LifecycleActions.Contains(action) ? 60 : 20));
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.invite);
                request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
                request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
                request.Content = new StringContent(Json.Write(new { action, @params = validated }), Encoding.UTF8, "application/json");
                using (HttpResponseMessage response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, deadline.Token))
                {
                    EnsureCurrent(current, cancellation);
                    int status = (int)response.StatusCode;
                    if (status != 200) throw new SafeFailure(ErrorMessage(action, status));
                    if (response.Content?.Headers.ContentType?.MediaType != "application/json")
                        throw new SafeFailure("服务器暂不支持创建隔离实例。");
                    string body = await ReadBody(response.Content, deadline.Token);
                    object result = Parse(action, body, Field(parameters, "operationId") as string);
                    EnsureCurrent(current, cancellation);
                    return result;
                }
            }
        }

        private static string ErrorMessage(string action, int status)
        {
            switch (status)
            {
                case 401: return "登录凭据已失效，请重新登录后查看创建进度。";
                case 403: return "此账号当前没有创建隔离实例的权限，请刷新清单。";
                case 404:
                case 405:
                case 501: return "服务器暂不支持此操作，请刷新实例清单。";
                case 429: return "操作过于频繁，请稍后再试。";
                case 409: return "实例名称已被使用或与首次提交不一致，请先查看最近的创建任务。";
                case 400: return "服务器无法接受本次请求，请检查名称或刷新创建进度。";
                default: return action == "create" ? "未收到提交结果，请查看进度或重试同一请求。" : "服务器暂时无法处理此操作，请稍后再试。";
            }
        }

        private static object Validate(string action, Dictionary<string, object> values)
        {
            if (action == "recent" && values.Count == 0) return new { };
            if (action == "status" && values.Count == 1 && Id(Field(values, "operationId")) is string operationId)
                return new { operationId };
            if (LifecycleActions.Contains(action))
            {
                string instanceId = Field(values, "instanceId") as string;
                if (instanceId == null || !ManagedInstanceId.IsMatch(instanceId))
                    throw new SafeFailure("仅支持对通过一键创建生成的隔离工作室执行启停或销毁。");
                if (action == "destroy")
                {
                    if (values.Count == 1) return new { instanceId };
                    if (values.Count == 2 && values.TryGetValue("keepVolume", out object kv) && kv is bool keepVolume)
                        return new { instanceId, keepVolume };
                    throw new SafeFailure("销毁请求参数无效。");
                }
                if (values.Count != 1) throw new SafeFailure("实例控制参数无效。");
                return new { instanceId };
            }
            if ((action == "preview" && (values.Count == 1 || values.Count == 2)) ||
                (action == "create" && (values.Count == 3 || values.Count == 4)))
            {
                string name = Name(Field(values, "name"));
                if (name == null) throw new SafeFailure("请输入 1 至 64 个可显示字符作为工作室名称。");
                string kind = null;
                if (values.ContainsKey("kind"))
                {
                    kind = Field(values, "kind") as string;
                    if (kind != "orca" && kind != "t3") throw new SafeFailure("工作室模板仅支持 Orca 或 T3 Code。");
                }
                if (action == "preview")
                {
                    if (values.Count == 2 && kind == null) throw new SafeFailure("预览参数包含未知字段。");
                    return kind == null ? (object)new { name } : new { name, kind };
                }
                if (values.Count == 4 && kind == null) throw new SafeFailure("创建参数包含未知字段。");
                string requestId = Id(Field(values, "requestId"));
                string password = Field(values, "password") as string;
                if (requestId == null) throw new SafeFailure("创建请求编号无效，请重新预览。");
                if (!Printable(password, 12, 128, true)) throw new SafeFailure("工作室密码需要 12 至 128 个可显示字符。");
                return kind == null ? (object)new { name, requestId, password } : new { name, kind, requestId, password };
            }
            throw new SafeFailure("创建请求参数无效。");
        }

        private static object Parse(string action, string body, string expectedOperationId)
        {
            Dictionary<string, object> root;
            try { root = Json.Read<Dictionary<string, object>>(body); }
            catch { throw new SafeFailure(Invalid); }
            if (root == null) throw new SafeFailure(Invalid);
            if (LifecycleActions.Contains(action))
            {
                string instanceId = Field(root, "instanceId") as string;
                if (instanceId == null || !ManagedInstanceId.IsMatch(instanceId)) throw new SafeFailure(Invalid);
                return new
                {
                    instanceId,
                    action = Field(root, "action") as string ?? action,
                    serviceState = Field(root, "serviceState") as string ?? "",
                    destroyed = Field(root, "destroyed") is bool d && d
                };
            }
            if (action == "preview")
            {
                var checks = Field(root, "existingTemplateChecks") as Dictionary<string, object>;
                string kind = Field(root, "kind") as string;
                if (kind != null && kind != "orca" && kind != "t3") throw new SafeFailure(Invalid);
                return new {
                    name = Name(Field(root, "name")) ?? throw new SafeFailure(Invalid),
                    kind = kind ?? "orca",
                    existingTemplateChecks = new {
                        diskHeadroom = Flag(checks, "diskHeadroom"), memoryHeadroom = Flag(checks, "memoryHeadroom"), templateFiles = Flag(checks, "templateFiles"),
                        exitGuard = Flag(checks, "exitGuard"), egressSocket = Flag(checks, "egressSocket"),
                        accountGateway = Flag(checks, "accountGateway")
                    },
                    volumeBytes = Bytes(root, "volumeBytes", 1), memoryLimitBytes = Bytes(root, "memoryLimitBytes", 1),
                    diskFreeBytes = Bytes(root, "diskFreeBytes", 0), memoryAvailableBytes = Bytes(root, "memoryAvailableBytes", 0)
                };
            }
            if (action == "recent")
            {
                IList rows = Field(root, "jobs") as IList;
                if (rows == null || rows.Count > 50) throw new SafeFailure(Invalid);
                var jobs = new List<object>(rows.Count);
                foreach (object row in rows) jobs.Add(Job(row as Dictionary<string, object>, null));
                return new { jobs = jobs.ToArray() };
            }
            return Job(root, expectedOperationId);
        }

        private static object Job(Dictionary<string, object> row, string expectedOperationId)
        {
            string operationId = Id(Field(row, "operationId")), instanceId = Field(row, "instanceId") as string;
            string name = Name(Field(row, "name")), username = Field(row, "username") as string;
            string state = Field(row, "state") as string, failureCode = Field(row, "failureCode") as string ?? "";
            string kind = Field(row, "kind") as string;
            if (kind == null && instanceId != null && instanceId.EndsWith("-t3", StringComparison.Ordinal)) kind = "t3";
            if (kind == null) kind = "orca";
            if (operationId == null || (expectedOperationId != null && expectedOperationId != operationId) ||
                name == null || username == null || !Username.IsMatch(username) ||
                (instanceId != username && instanceId != username + "-orca" && instanceId != username + "-t3") ||
                (kind != "orca" && kind != "t3") || !States.Contains(state) ||
                (failureCode.Length != 0 && (state != "failed" || !FailureCode.IsMatch(failureCode))))
                throw new SafeFailure(Invalid);
            return new { operationId, instanceId, name, kind, username, state, failureCode };
        }

        private static object Field(Dictionary<string, object> map, string key)
        { return map != null && map.TryGetValue(key, out object value) ? value : null; }

        private static bool Flag(Dictionary<string, object> map, string key)
        { return Field(map, key) is bool value ? value : throw new SafeFailure(Invalid); }

        private static long Bytes(Dictionary<string, object> map, string key, int minimum)
        {
            double? value = ServerStatusClient.Number(Field(map, key), minimum, 9007199254740991d);
            if (!value.HasValue || Math.Truncate(value.Value) != value.Value) throw new SafeFailure(Invalid);
            return (long)value.Value;
        }

        private static string Id(object value) { return value is string id && HexId.IsMatch(id) ? id : null; }

        private static string Name(object value)
        {
            string name = value as string;
            if (name == null || name.Length > 512) return null;
            try { name = name.Normalize(NormalizationForm.FormC).Trim(); }
            catch (ArgumentException) { return null; }
            return Printable(name, 1, 64, false) ? name : null;
        }

        private static bool Printable(string text, int minimum, int maximum, bool password)
        {
            if (text == null || text.Length < minimum || text.Length > maximum * 2) return false;
            int count = 0;
            for (int i = 0; i < text.Length; i++)
            {
                int category = (int)CharUnicodeInfo.GetUnicodeCategory(text, i);
                if (category >= (int)UnicodeCategory.Control && category <= (int)UnicodeCategory.PrivateUse ||
                    category == (int)UnicodeCategory.OtherNotAssigned || category == (int)UnicodeCategory.LineSeparator ||
                    category == (int)UnicodeCategory.ParagraphSeparator ||
                    (password && category == (int)UnicodeCategory.SpaceSeparator && text[i] != ' ')) return false;
                if (Char.IsSurrogatePair(text, i)) i++;
                count++;
            }
            return count >= minimum && count <= maximum;
        }

        private static void EnsureCurrent(Func<bool> current, CancellationToken cancellation)
        {
            cancellation.ThrowIfCancellationRequested();
            if (current == null || !current()) throw new SafeFailure("账号或创建权限已变化，请刷新实例清单。");
        }

        private static async Task<string> ReadBody(HttpContent content, CancellationToken cancellation)
        {
            if (content.Headers.ContentLength.GetValueOrDefault() > MaxBody) throw new SafeFailure(Invalid);
            using (Stream source = await content.ReadAsStreamAsync())
            using (var buffer = new MemoryStream())
            {
                byte[] block = new byte[4096]; int count;
                while ((count = await source.ReadAsync(block, 0, block.Length, cancellation)) > 0)
                {
                    if (buffer.Length + count > MaxBody) throw new SafeFailure(Invalid);
                    buffer.Write(block, 0, count);
                }
                return Encoding.UTF8.GetString(buffer.ToArray());
            }
        }

        public void Dispose() { client.Dispose(); }
    }
}
