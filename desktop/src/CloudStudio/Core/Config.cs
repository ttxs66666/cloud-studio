using System;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

namespace OrcaWorkbench
{
    // Optional embedded config holds only a public login endpoint and build identity.
    // When omitted (open-source generic builds), the user enters the server URL on
    // the login screen and it is saved in state.json.
    internal sealed class LauncherConfig
    {
        public string authOrigin { get; set; }
        public string baseUrl { get; set; }
        public string invite { get; set; }
        public string deviceRegistrationKey { get; set; }
        public string buildId { get; set; }
        public Uri Origin { get; private set; }
        public string Problem { get; private set; }
        public bool Embedded { get; private set; }
        public bool Ready { get { return Problem == null; } }
        public bool AccountLogin { get { return !String.IsNullOrEmpty(authOrigin); } }

        public static LauncherConfig Public(string authOrigin, string buildId, bool embedded = false)
        {
            Uri origin;
            if (!ValidOrigin(authOrigin, out origin) || String.IsNullOrWhiteSpace(buildId) ||
                !Regex.IsMatch(buildId, @"\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z"))
                return Invalid("请先填写云端工作室服务器地址（HTTPS）。");
            string normalized = origin.GetLeftPart(UriPartial.Authority);
            return new LauncherConfig
            {
                authOrigin = normalized,
                baseUrl = normalized,
                Origin = origin,
                buildId = buildId,
                Embedded = embedded,
                Problem = "请先登录云端工作室账号。"
            };
        }

        public static LauncherConfig Unconfigured()
        {
            return new LauncherConfig { buildId = "community", Problem = "请先填写云端工作室服务器地址（HTTPS）。" };
        }

        internal static bool ValidOrigin(string value, out Uri origin)
        {
            return Uri.TryCreate(value, UriKind.Absolute, out origin) && origin.Scheme == Uri.UriSchemeHttps &&
                origin.UserInfo.Length == 0 && origin.Query.Length == 0 && origin.Fragment.Length == 0 &&
                (origin.AbsolutePath == "/" || origin.AbsolutePath == "") && !ContainsControl(value);
        }

        public static string NormalizeOrigin(string value)
        {
            if (String.IsNullOrWhiteSpace(value)) return "";
            string trimmed = value.Trim().TrimEnd('/');
            Uri origin;
            if (!ValidOrigin(trimmed + "/", out origin)) return "";
            return origin.GetLeftPart(UriPartial.Authority);
        }

        public static LauncherConfig Load(string savedServerUrl = null)
        {
            try
            {
                using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("launcher-config.json"))
                {
                    if (stream != null)
                    {
                        using (StreamReader reader = new StreamReader(stream, Encoding.UTF8, true))
                        {
                            LauncherConfig value = Json.Read<LauncherConfig>(reader.ReadToEnd());
                            if (value != null && value.AccountLogin)
                                return Public(value.authOrigin, String.IsNullOrWhiteSpace(value.buildId) ? "cloud-studio" : value.buildId, true);
                        }
                    }
                }
            }
            catch { }

            string normalized = NormalizeOrigin(savedServerUrl);
            if (!String.IsNullOrEmpty(normalized)) return Public(normalized, "community", false);
            return Unconfigured();
        }

        public static LauncherConfig Validate(LauncherConfig config)
        {
            Uri origin;
            if (config == null || !Uri.TryCreate(config.baseUrl, UriKind.Absolute, out origin) ||
                origin.Scheme != Uri.UriSchemeHttps || origin.UserInfo.Length != 0 ||
                origin.Query.Length != 0 || origin.Fragment.Length != 0 || origin.AbsolutePath != "/")
                return Invalid("服务器地址无效，需要完整的 HTTPS 地址。");
            if (String.IsNullOrWhiteSpace(config.buildId) ||
                !Regex.IsMatch(config.buildId, @"\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z") ||
                config.buildId == "." || config.buildId == "..")
                return Invalid("此版本的构建标识无效。");
            config.Origin = origin;
            config.baseUrl = origin.GetLeftPart(UriPartial.Authority);
            if (String.IsNullOrWhiteSpace(config.invite) || config.invite.IndexOf("待", StringComparison.Ordinal) >= 0 ||
                config.invite.IndexOf("PLACEHOLDER", StringComparison.OrdinalIgnoreCase) >= 0 ||
                config.invite.Length < 12 || config.invite.Length > 8192 || ContainsControl(config.invite))
                config.Problem = "缺少有效的访问凭证，请重新登录。";
            return config;
        }

        public bool IsSameOrigin(string value)
        {
            Uri target;
            return Origin != null && Uri.TryCreate(value, UriKind.Absolute, out target) &&
                target.Scheme == Uri.UriSchemeHttps && target.UserInfo.Length == 0 &&
                String.Equals(target.IdnHost, Origin.IdnHost, StringComparison.OrdinalIgnoreCase) && target.Port == Origin.Port &&
                !ContainsControl(value);
        }

        public string HostLabel
        {
            get { return Origin == null ? "" : (Origin.IsDefaultPort ? Origin.Host : Origin.Host + ":" + Origin.Port); }
        }

        public static bool ContainsControl(string value)
        {
            if (value == null) return false;
            foreach (char character in value) if (Char.IsControl(character)) return true;
            return false;
        }
        private static LauncherConfig Invalid(string problem) { return new LauncherConfig { Problem = problem }; }
    }

    // Optional: GitHub Releases update channel (public repo needs no token; private repo may set token).
    internal sealed class UpdateConfig
    {
        public string repoUrl { get; set; }
        public string token { get; set; }
        public bool Ready { get; private set; }

        public static UpdateConfig Load()
        {
            try
            {
                using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("update-config.json"))
                {
                    if (stream == null) return new UpdateConfig();
                    using (StreamReader reader = new StreamReader(stream, Encoding.UTF8, true))
                        return Validate(Json.Read<UpdateConfig>(reader.ReadToEnd()));
                }
            }
            catch { return new UpdateConfig(); }
        }

        public static UpdateConfig Validate(UpdateConfig config)
        {
            if (config == null) return new UpdateConfig();
            bool validRepo = config.repoUrl != null &&
                Regex.IsMatch(config.repoUrl, @"\Ahttps://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}\z");
            bool validToken = String.IsNullOrEmpty(config.token) ||
                Regex.IsMatch(config.token, @"\A[A-Za-z0-9_]{20,255}\z");
            config.Ready = validRepo && validToken;
            return config;
        }
    }

    internal static class Json
    {
        public static T Read<T>(string text) { return Serializer().Deserialize<T>(text); }
        public static object ReadObject(string text) { return Serializer().DeserializeObject(text); }
        public static string Write(object value) { return Serializer().Serialize(value); }
        private static JavaScriptSerializer Serializer() { return new JavaScriptSerializer { MaxJsonLength = 8 * 1024 * 1024, RecursionLimit = 24 }; }
    }

    internal sealed class SafeFailure : Exception
    {
        public bool SessionConflict { get; private set; }
        public SafeFailure(string message, bool sessionConflict = false) : base(message) { SessionConflict = sessionConflict; }
    }

    internal static class NetworkPolicy
    {
        public static void Configure()
        {
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
        }
        public static string Explain(HttpRequestException failure)
        {
            Exception current = failure;
            while (current != null)
            {
                WebException web = current as WebException;
                if (web != null)
                {
                    if (web.Status == WebExceptionStatus.TrustFailure || web.Status == WebExceptionStatus.SecureChannelFailure)
                        return "HTTPS 证书或加密连接验证失败，请确认服务器 TLS 配置。";
                    if (web.Status == WebExceptionStatus.NameResolutionFailure || web.Status == WebExceptionStatus.ProxyNameResolutionFailure)
                        return "服务器地址或系统代理暂时无法解析，请检查网络后重试。";
                    if (web.Status == WebExceptionStatus.ConnectFailure)
                        return "无法连接云端服务器，请确认服务器已启动且网络可用。";
                }
                current = current.InnerException;
            }
            return "云端连接未完成，请稍后重试。";
        }
    }
}
