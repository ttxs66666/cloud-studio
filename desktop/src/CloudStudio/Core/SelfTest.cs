using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    // Offline checks (no network). Ported from the original launcher's self-test
    // and extended for the new app. Run with: OrcaWorkbench.exe --self-test out.json
    internal static class SelfTest
    {
        public static int Run(string output)
        {
            List<string> passed = new List<string>();
            try
            {
                NetworkPolicy.Configure();
                Check(ServicePointManager.SecurityProtocol == SecurityProtocolType.Tls12, "process-tls12-policy", passed);
                string classified = NetworkPolicy.Explain(new HttpRequestException("not-for-display", new WebException("not-for-display", WebExceptionStatus.TrustFailure)));
                Check(classified.IndexOf("HTTPS", StringComparison.Ordinal) >= 0 && classified.IndexOf("not-for-display", StringComparison.Ordinal) < 0, "safe-tls-error-classification", passed);
                RuntimeSessionTests.Run(passed);
                BackendTests(passed);
                TenantAuthTests.Run(passed);
                DualWorkbenchTests.Run(passed);
                InstanceInventoryTests.Run(passed);
                InstanceCreationTests.Run(passed);
                AccountManagementTests.Run(passed);

                LauncherConfig config = LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test", invite = "unit-test-invitation-123456", buildId = "self-test" });
                Check(config.Ready, "valid-configuration", passed);
                Check(config.IsSameOrigin("https://example.test/#pair=one-time-test"), "same-origin-pair-fragment", passed);
                Check(!config.IsSameOrigin("http://example.test/") && !config.IsSameOrigin("https://example.test.evil/") &&
                    !config.IsSameOrigin("https://user@example.test/") && !config.IsSameOrigin("https://example.test:444/") &&
                    !config.IsSameOrigin("about:blank") && !config.IsSameOrigin("https://example.test/\n"), "reject-unsafe-workbench-targets", passed);
                Check(!LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test", invite = "待父agent填", buildId = "test" }).Ready, "placeholder-config-blocked", passed);
                Check(!LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test", invite = "unit-test-value", buildId = "../../outside" }).Ready, "build-path-traversal-blocked", passed);
                Check(!LauncherConfig.Validate(new LauncherConfig { baseUrl = "http://example.test", invite = "unit-test-invitation-123456", buildId = "x" }).Ready, "plain-http-origin-blocked", passed);
                Check(config.HostLabel == "example.test", "host-label-without-scheme", passed);

                Check(PairingData.ValidMobileUrl("orca://pair?code=eyJ0ZXN0Ijp0cnVlfQ") && PairingData.ValidMobileUrl("orca://pair#legacy-code") &&
                    !PairingData.ValidMobileUrl("https://evil.test/?code=123") && !PairingData.ValidMobileUrl("orca://pair?code=abc\r\n") &&
                    !PairingData.ValidMobileUrl("orca://pair/other?code=abc"), "official-mobile-scheme-only", passed);
                DateTimeOffset expiry;
                Check(PairingData.TryReadExpiry("2026-11-18T19:30:00.123Z", out expiry) && PairingData.TryReadExpiry("2026-11-18T19:30:00+08:00", out expiry) &&
                    !PairingData.TryReadExpiry("2026-11-18T19:30:00", out expiry) && !PairingData.TryReadExpiry("11/18/2026 19:30", out expiry), "iso8601-expiry-with-timezone", passed);
                DateTimeOffset serverNow = new DateTimeOffset(2026, 11, 18, 9, 0, 0, TimeSpan.Zero);
                DateTimeOffset localAhead = serverNow.AddMinutes(7), localBehind = serverNow.AddMinutes(-15);
                string serverExpiry = serverNow.AddSeconds(180).ToString("O");
                Check(PairingData.TryLocalExpiry(serverExpiry, serverNow, localAhead, out expiry) && (expiry - localAhead).TotalSeconds == 178 &&
                    PairingData.TryLocalExpiry(serverExpiry, serverNow, localBehind, out expiry) && (expiry - localBehind).TotalSeconds == 178, "server-date-neutralizes-both-clock-offsets", passed);
                Check(PairingData.TryLocalExpiry(serverNow.AddSeconds(45).ToString("O"), serverNow, localAhead, out expiry) && (expiry - localAhead).TotalSeconds == 43 &&
                    PairingData.TryLocalExpiry(serverNow.AddDays(1).ToString("O"), serverNow, localAhead, out expiry) && (expiry - localAhead).TotalSeconds == 178, "server-date-margin-and-lease-cap", passed);
                Check(!PairingData.TryLocalExpiry(serverNow.AddSeconds(1).ToString("O"), serverNow, localAhead, out expiry) &&
                    !PairingData.TryLocalExpiry(serverNow.AddSeconds(-30).ToString("O"), serverNow, localBehind, out expiry), "near-expired-server-lease-rejected", passed);
                Check(PairingData.TryLocalExpiry(localAhead.AddSeconds(45).ToString("O"), null, localAhead, out expiry) && (expiry - localAhead).TotalSeconds == 45 &&
                    PairingData.TryLocalExpiry(localAhead.AddMinutes(10).ToString("O"), null, localAhead, out expiry) && (expiry - localAhead).TotalSeconds == 180 &&
                    !PairingData.TryLocalExpiry(localAhead.AddSeconds(-1).ToString("O"), null, localAhead, out expiry), "missing-date-absolute-fallback-with-180-second-cap", passed);

                bool badImage = false;
                try { PairingData.ValidPng("not-a-png"); } catch (SafeFailure) { badImage = true; }
                Check(badImage, "invalid-image-blocked", passed);
                using (Bitmap bitmap = new Bitmap(32, 32))
                using (MemoryStream buffer = new MemoryStream())
                {
                    bitmap.Save(buffer, ImageFormat.Png);
                    string url = PairingData.PngDataUrl(Convert.ToBase64String(buffer.ToArray()));
                    Check(url.StartsWith("data:image/png;base64,", StringComparison.Ordinal), "png-validation-data-url", passed);
                }
                using (Bitmap tiny = new Bitmap(8, 8))
                using (MemoryStream buffer = new MemoryStream())
                {
                    tiny.Save(buffer, ImageFormat.Png);
                    bool refused = false;
                    try { PairingData.ValidPng(Convert.ToBase64String(buffer.ToArray())); } catch (SafeFailure) { refused = true; }
                    Check(refused, "png-dimension-limits", passed);
                }

                AppState state = new AppState { installationId = Guid.NewGuid().ToString("N"), settings = AppSettings.Defaults() };
                string serialized = Json.Write(state);
                Check(serialized.IndexOf("invite", StringComparison.OrdinalIgnoreCase) < 0 && serialized.IndexOf("pair", StringComparison.OrdinalIgnoreCase) < 0 &&
                    serialized.IndexOf("token", StringComparison.OrdinalIgnoreCase) < 0, "state-has-no-credentials", passed);
                AppSettings odd = new AppSettings { closeAction = "explode", window = new int[] { 1, 2 } };
                odd.Normalize();
                Check(odd.closeAction == "tray" && odd.window == null, "settings-normalized", passed);

                string syntheticPat = "github_" + "pat_" + new string('A', 40);
                Check(UpdateConfig.Validate(new UpdateConfig { repoUrl = "https://github.com/someone/cloud-studio", token = "" }).Ready &&
                    UpdateConfig.Validate(new UpdateConfig { repoUrl = "https://github.com/someone/cloud-studio", token = syntheticPat }).Ready, "update-config-valid", passed);
                Check(!UpdateConfig.Validate(new UpdateConfig { repoUrl = "https://evil.test/someone/repo", token = syntheticPat }).Ready &&
                    !UpdateConfig.Validate(new UpdateConfig { repoUrl = "https://github.com/someone/repo", token = "short" }).Ready &&
                    !UpdateConfig.Validate(new UpdateConfig { repoUrl = "https://github.com/someone/repo/../x", token = syntheticPat }).Ready, "update-config-rejects-bad-values", passed);

                LauncherConfig scoped = LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test/", invite = "unit-test-invitation-123456", buildId = "b1" });
                string legacy = AppInstance.LegacyScope(scoped);
                Check(legacy.StartsWith("Local\\OrcaLauncher-", StringComparison.Ordinal) && legacy.Length == "Local\\OrcaLauncher-".Length + 64 &&
                    legacy.Substring(19) == legacy.Substring(19).ToUpperInvariant(), "legacy-scope-matches-original-format", passed);
                Check(AppInstance.Scope(scoped) != legacy && AppInstance.Scope(scoped).StartsWith("Local\\CloudStudio-", StringComparison.Ordinal), "own-scope-distinct-from-legacy", passed);
                string mutexName = LocalBackend.ServiceMutexName(@"C:\Users\tester\AppData\Local\CloudStudio\LocalTools");
                Check(mutexName == "Local\\CloudStudioBackend-" + Sha256Hex(@"c:\users\tester\appdata\local\cloudstudio\localtools").Substring(0, 24), "service-mutex-name-matches-backend", passed);

                Check(SnapshotStore.ParseColor("rgb(30, 31, 34)") == Color.FromArgb(255, 30, 31, 34) && SnapshotStore.ParseColor("rgba(1, 2, 3, 1)") != null &&
                    SnapshotStore.ParseColor("rgba(0, 0, 0, 0)") == null && SnapshotStore.ParseColor("red") == null && SnapshotStore.ParseColor("rgb(300, 0, 0)") == null,
                    "snapshot-background-colour-parsing", passed);
                string snapDir = Path.Combine(Path.GetTempPath(), "orca-selftest-" + Guid.NewGuid().ToString("N"));
                try
                {
                    byte[] fakeJpeg = new byte[4096]; fakeJpeg[0] = 0xFF; fakeJpeg[1] = 0xD8; fakeJpeg[4095] = 0x42;
                    SnapshotStore.Save(snapDir, fakeJpeg, new SnapshotMeta { bg = "rgb(30, 31, 34)", textLen = 884, width = 1232, height = 720, dpr = 1.25, savedAt = 1 });
                    byte[] stored = File.ReadAllBytes(SnapshotStore.ImagePath(snapDir));
                    byte[] back = SnapshotStore.LoadImage(snapDir);
                    SnapshotMeta meta = SnapshotStore.LoadMeta(snapDir);
                    Check(back != null && back.Length == 4096 && back[4095] == 0x42 && stored.Length > 4096 && !(stored[0] == 0xFF && stored[1] == 0xD8) &&
                        meta != null && meta.textLen == 884 && meta.width == 1232, "snapshot-encrypted-roundtrip", passed);
                    SnapshotStore.Clear(snapDir);
                    Check(SnapshotStore.LoadImage(snapDir) == null && SnapshotStore.LoadMeta(snapDir) == null, "snapshot-clear", passed);
                }
                finally { try { Directory.Delete(snapDir, true); } catch { } }
                AppSettings legacySettings = Json.Read<AppSettings>("{\"closeAction\":\"tray\"}");
                Check(legacySettings.PreloadEnabled && Json.Write(legacySettings).IndexOf("PreloadEnabled", StringComparison.Ordinal) < 0, "preload-defaults-on-for-existing-state", passed);

                Check(LauncherConfig.Load() != null && UpdateConfig.Load() != null, "embedded-configuration-loads", passed);
                using (Stream iconStream = Assembly.GetExecutingAssembly().GetManifestResourceStream("studio.ico"))
                using (Icon icon = new Icon(iconStream)) Check(icon.Width > 0, "embedded-icon-loads", passed);
                string appId = AppInstance.AppUserModelId();
                Check((appId == "velopack.CloudStudio" || appId.StartsWith("velopack.CloudStudio.test-", StringComparison.Ordinal)) &&
                    appId.Length <= 128 && appId.IndexOf(' ') < 0, "taskbar-identity-matches-shortcuts", passed);
                Check(Native.GetAppUserModelId() == appId, "taskbar-identity-applied", passed);
                Size smallIcon = System.Windows.Forms.SystemInformation.SmallIconSize;
                using (Icon big = MainForm.LoadIcon())
                using (Icon tray = new Icon(big, smallIcon))
                    Check(tray.Width == smallIcon.Width && tray.Height == smallIcon.Height && big.Width > smallIcon.Width, "tray-icon-uses-small-frame", passed);
                ServerStatusTests(passed);
                Check(File.Exists(Path.Combine(AppPaths.UiDirectory, "index.html")) && File.Exists(Path.Combine(AppPaths.UiDirectory, "app.js")), "ui-files-present", passed);

                File.WriteAllText(output, Json.Write(new { ok = true, networkUsed = false, checks = passed }), new UTF8Encoding(false));
                return 0;
            }
            catch (Exception failure)
            {
                File.WriteAllText(output, Json.Write(new { ok = false, networkUsed = false, passedChecks = passed, failedAfter = passed.Count, kind = failure.GetType().Name }), new UTF8Encoding(false));
                return 1;
            }
        }

        // Offline: canned HTTP answers for the server status endpoint.
        private sealed class CannedHandler : HttpMessageHandler
        {
            private readonly int status; private readonly string media, body;
            public string LastAuth, LastUrl, LastMethod, LastBody;
            public CannedHandler(int status, string media, string body) { this.status = status; this.media = media; this.body = body; }
            protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
            {
                LastAuth = request.Headers.Authorization == null ? null : request.Headers.Authorization.Scheme + " " + request.Headers.Authorization.Parameter;
                LastUrl = request.RequestUri.PathAndQuery;
                LastMethod = request.Method.Method;
                LastBody = request.Content == null ? null : request.Content.ReadAsStringAsync().GetAwaiter().GetResult();
                return Task.FromResult(new HttpResponseMessage((HttpStatusCode)status) { Content = new StringContent(body ?? "", Encoding.UTF8, media) });
            }
        }

        private static void ServerStatusTests(List<string> passed)
        {
            LauncherConfig config = LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test", invite = "unit-test-invitation-123456", buildId = "b1" });
            Func<int, string, string, CannedHandler, object> fetch = (status, media, body, handler) =>
            {
                handler = handler ?? new CannedHandler(status, media, body);
                using (ServerStatusClient client = new ServerStatusClient(handler))
                    return client.FetchAsync(config, "full", 0, CancellationToken.None).GetAwaiter().GetResult();
            };
            Func<object, string> stateOf = (reply) => (string)reply.GetType().GetProperty("state").GetValue(reply, null);
            string ok = "{\"ok\":true,\"sampledAt\":1795000000000,\"host\":{\"name\":\"vm\\u0007-1\",\"uptimeSec\":3600},\"cpu\":{\"percent\":250,\"cores\":4,\"load1\":0.5}," +
                "\"memory\":{\"totalBytes\":8000000000,\"usedBytes\":3000000000,\"availableBytes\":5000000000},\"network\":{\"rxBytesPerSec\":1000,\"txBytesPerSec\":2000,\"txCapacityBitsPerSec\":5000000}," +
                "\"history\":{\"intervalSec\":2,\"points\":[[1,10,1,1,1],[1,20,2,2,2],[3,\"x\",3,3,3],[4,30,4,4,4]]},\"secret\":\"do-not-pass\"," +
                "\"proxyProtection\":{\"enabled\":true,\"checkedAt\":1795000000000,\"state\":\"local_ready\",\"componentsReady\":true,\"egressReachable\":null,\"kernelProtectionVerified\":null,\"detail\":\"x\"}}";
            CannedHandler seen = new CannedHandler(200, "application/json", ok);
            object good = fetch(0, null, null, seen);
            string json = Json.Write(good);
            Check(stateOf(good) == "ok" && json.IndexOf("do-not-pass", StringComparison.Ordinal) < 0 && json.IndexOf("\"percent\":100", StringComparison.Ordinal) >= 0 &&
                json.IndexOf("\"name\":\"vm-1\"", StringComparison.Ordinal) >= 0 && seen.LastAuth == "Bearer unit-test-invitation-123456" &&
                seen.LastUrl == ServerStatusClient.Path + "?history=full", "server-status-known-fields-only", passed);
            Check(json.IndexOf("[1,10,1,1,1],[3,null,3,3,3],[4,30,4,4,4]", StringComparison.Ordinal) >= 0, "server-status-history-cleaned", passed);
            Check(json.IndexOf("\"state\":\"local_ready\"", StringComparison.Ordinal) >= 0 && json.IndexOf("\"egressReachable\":null", StringComparison.Ordinal) >= 0 &&
                json.IndexOf("\"kernelProtectionVerified\":null", StringComparison.Ordinal) >= 0 && json.IndexOf("\"detail\"", StringComparison.Ordinal) < 0,
                "server-status-proxy-unverified-stays-null", passed);
            ProfileAndThemeTests(passed);
            Check(stateOf(fetch(404, "text/html", "<html></html>", null)) == "unsupported" && stateOf(fetch(200, "text/html", "<html></html>", null)) == "unsupported" &&
                stateOf(fetch(403, "application/json", "{}", null)) == "forbidden" && stateOf(fetch(401, "application/json", "{}", null)) == "unauthorized" &&
                stateOf(fetch(200, "application/json", "{\"ok\":false}", null)) == "error", "server-status-states", passed);
        }

        private static string PngDataUrl(int width, int height)
        {
            using (Bitmap image = new Bitmap(width, height))
            using (MemoryStream stream = new MemoryStream())
            {
                using (Graphics g = Graphics.FromImage(image)) g.Clear(Color.SteelBlue);
                image.Save(stream, ImageFormat.Png);
                return "data:image/png;base64," + Convert.ToBase64String(stream.ToArray());
            }
        }

        private static void ProfileAndThemeTests(List<string> passed)
        {
            string emoji = "🐋";
            Check(AccountProfileClient.ValidName("  我的昵称 ") == "我的昵称" && AccountProfileClient.ValidName(emoji) == emoji &&
                AccountProfileClient.ValidName(String.Concat(System.Linq.Enumerable.Repeat(emoji, 64))) != null &&
                AccountProfileClient.ValidName(new string('a', 65)) == null && AccountProfileClient.ValidName("   ") == null &&
                AccountProfileClient.ValidName("a\nb") == null && AccountProfileClient.ValidName("‮evil") == null &&
                AccountProfileClient.ValidName("a\uD83Db") == null, "profile-name-rules", passed);
            Check(AccountProfileClient.ValidAvatar(PngDataUrl(64, 64)) && !AccountProfileClient.ValidAvatar(PngDataUrl(300, 40)) &&
                !AccountProfileClient.ValidAvatar("data:image/jpeg;base64,AAAA") && !AccountProfileClient.ValidAvatar("data:image/png;base64,***"),
                "profile-avatar-rules", passed);

            LauncherConfig config = LauncherConfig.Validate(new LauncherConfig { baseUrl = "https://example.test", invite = "unit-test-invitation-123456", buildId = "b1" });
            CannedHandler handler = new CannedHandler(200, "application/json", "{\"ok\":true,\"displayName\":\"新名字\",\"avatarDataUrl\":\"data:image/svg+xml;base64,PHN2Zz4=\",\"updatedAt\":1795000000000}");
            object saved;
            using (AccountProfileClient client = new AccountProfileClient(handler))
                saved = client.UpdateAsync(config, true, " 新名字 ", true, null, CancellationToken.None).GetAwaiter().GetResult();
            string json = Json.Write(saved);
            Check(handler.LastMethod == "PATCH" && handler.LastUrl == AccountProfileClient.Path && handler.LastAuth == "Bearer unit-test-invitation-123456" &&
                handler.LastBody == "{\"displayName\":\"新名字\",\"avatarDataUrl\":null}" &&
                json.IndexOf("\"displayName\":\"新名字\"", StringComparison.Ordinal) >= 0 && json.IndexOf("\"avatarDataUrl\":null", StringComparison.Ordinal) >= 0,
                "profile-patch-sends-only-changes", passed);
            bool refused = false;
            using (AccountProfileClient client = new AccountProfileClient(new CannedHandler(200, "application/json", "{}")))
                try { client.UpdateAsync(config, false, "", false, null, CancellationToken.None).GetAwaiter().GetResult(); } catch (SafeFailure) { refused = true; }
            Check(refused, "profile-empty-update-refused", passed);

            AppSettings skin = Json.Read<AppSettings>("{\"closeAction\":\"tray\",\"theme\":\"neon\"}");
            skin.Normalize();
            AppSettings warm = Json.Read<AppSettings>("{\"closeAction\":\"tray\",\"theme\":\"dark\"}");
            warm.Normalize();
            Check(skin.theme == "light" && warm.theme == "dark" && MainForm.EffectiveTheme("deep") == "deep" && MainForm.EffectiveTheme("bogus") == "light" &&
                MainForm.ThemeCanvas("dark") != MainForm.ThemeCanvas("light"), "skin-setting-normalized", passed);
            Check(!MainForm.ThemeSnapshotCompatible(null, "dark") &&
                !MainForm.ThemeSnapshotCompatible(new SnapshotMeta { bg = "rgb(31, 30, 29)" }, "dark"), "skin-no-legacy-snapshot-assumption", passed);
            Check(MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "dark", bg = "rgb(31, 30, 29)" }, "dark") &&
                MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "deep", bg = "rgb(10, 18, 38)" }, "deep") &&
                MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "light", bg = "rgb(255, 255, 255)" }, "light"), "skin-matching-snapshot-reused", passed);
            Check(!MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "light", bg = "rgb(255, 255, 255)" }, "dark") &&
                !MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "dark", bg = "rgb(31, 30, 29)" }, "deep") &&
                !MainForm.ThemeSnapshotCompatible(new SnapshotMeta { skin = "dark", bg = "rgb(255, 255, 255)" }, "dark"), "skin-mismatched-snapshot-rejected", passed);
        }

        private static void BackendTests(List<string> passed)
        {
            Dictionary<string, object> command = Json.Read<Dictionary<string, object>>(LocalBackend.CommandLine("offline", "desktop", new { enabled = false }));
            Check((string)command["id"] == "offline" && (string)command["method"] == "desktop" && command.ContainsKey("params"), "local-backend-ndjson-command-envelope", passed);
            BackendStatus status = Json.Read<BackendStatus>(LocalBackend.Result("{\"id\":\"offline\",\"ok\":true,\"result\":{\"paired\":false,\"desktop_enabled\":false,\"state\":\"disconnected\"}}", "offline"));
            Check(!status.paired && !status.desktop_enabled && status.state == "disconnected", "local-backend-status-defaults-no-control", passed);
            Check(LocalBackend.AuthMode(status) == "totp" && !LocalBackend.CanConnect(new BackendStatus { paired = true }), "legacy-backend-requires-authenticator", passed);
            BackendStatus hybrid = Json.Read<BackendStatus>("{\"paired\":true,\"auth_mode\":\"hybrid\",\"authentication_enabled\":true,\"local_access_enabled\":true,\"authorization_source\":\"local\"}");
            Check(LocalBackend.CanConnect(hybrid) && hybrid.local_access_enabled && hybrid.authentication_enabled == true && hybrid.authorization_source == "local", "hybrid-status-allows-connect-before-totp-binding", passed);
            BackendStatus off = Json.Read<BackendStatus>("{\"paired\":true,\"auth_mode\":\"off\",\"authentication_enabled\":false,\"control_paused\":true}");
            Check(LocalBackend.CanConnect(off) && off.control_paused && off.authentication_enabled == false, "off-status-preserves-explicit-pause", passed);
            Check(LocalBackend.AuthMode(new BackendStatus { auth_mode = "unknown" }) == "totp" && !LocalBackend.CanConnect(new BackendStatus { auth_mode = "hybrid" }), "auth-mode-unknown-fails-to-totp-unregistered-blocked", passed);
            bool refused = false;
            try { LocalBackend.Result("{\"id\":\"offline\",\"ok\":false,\"error\":\"secret-do-not-show\"}", "offline"); }
            catch (SafeFailure e) { refused = !e.Message.Contains("secret-do-not-show"); }
            Check(refused, "local-backend-error-never-echoes-protocol-secret", passed);
            refused = false;
            try { LocalBackend.Result("{\"id\":\"other\",\"ok\":true}", "offline"); } catch (SafeFailure) { refused = true; }
            Check(refused, "local-backend-reply-id-must-match", passed);
            string shown = null;
            try { LocalBackend.Result("{\"id\":\"offline\",\"ok\":false,\"error\":\"请先断开，再改变工作目录。\"}", "offline"); }
            catch (SafeFailure e) { shown = e.Message; }
            Check(shown == "请先断开，再改变工作目录。", "local-backend-chinese-guidance-shown", passed);
            Check(LocalBackend.SafeServiceMessage("配对失败：token=abcdefghijklmnopqrstuvwxyz0123") != "配对失败：token=abcdefghijklmnopqrstuvwxyz0123" &&
                LocalBackend.SafeServiceMessage("请访问 https://example.test 获取") != "请访问 https://example.test 获取" &&
                LocalBackend.SafeServiceMessage(new string('中', 260)).Length < 100, "local-backend-token-like-messages-hidden", passed);
        }

        private static string Sha256Hex(string text)
        {
            using (System.Security.Cryptography.SHA256 sha = System.Security.Cryptography.SHA256.Create())
                return BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(text))).Replace("-", "").ToLowerInvariant();
        }

        private static void Check(bool condition, string name, List<string> passed)
        { if (!condition) throw new InvalidOperationException(name); passed.Add(name); }
    }
}
