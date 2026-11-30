using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal static class TenantAuthTests
    {
        public static void Run(List<string> passed)
        {
            LauncherConfig publicConfig = LauncherConfig.Public("https://auth.example.test", "account-test");
            Check(publicConfig.AccountLogin && !publicConfig.Ready && publicConfig.invite == null && publicConfig.deviceRegistrationKey == null,
                "public-config-has-no-tenant-access", passed);
            Check(!LauncherConfig.Public("http://auth.example.test", "test").AccountLogin &&
                !LauncherConfig.Public("https://user@auth.example.test/", "test").AccountLogin &&
                !LauncherConfig.Public("https://auth.example.test/?token=x", "test").AccountLogin,
                "auth-origin-rejects-http-userinfo-query", passed);
            string root = Path.Combine(Path.GetTempPath(), "orca-account-test-" + Guid.NewGuid().ToString("N"));
            try
            {
                string installation = Guid.NewGuid().ToString("N");
                TenantSessionStore sessions = new TenantSessionStore(root, publicConfig.authOrigin, installation);
                const string secret = "offline-session-test-not-a-real-credential";
                string browserId = Guid.NewGuid().ToString("N");
                sessions.Save(secret, browserId);
                var saved = sessions.Load();
                Check(saved.SessionToken == secret && saved.BrowserId == browserId && Encoding.UTF8.GetString(File.ReadAllBytes(Path.Combine(root, "account-session.bin"))).IndexOf(secret, StringComparison.Ordinal) < 0,
                    "remember-session-dpapi-roundtrip-no-plaintext", passed);
                Check(new TenantSessionStore(root, publicConfig.authOrigin, "different-installation").Load() == null &&
                    new TenantSessionStore(root, "https://other.example.test", installation).Load() == null,
                    "remember-session-bound-to-installation-and-auth-origin", passed);
                sessions.Clear(); Check(sessions.Load() == null, "logout-removes-remembered-session", passed);
                TenantProfile a = Profile("account-a", "trial", "https://trial.example.test");
                TenantProfile b = Profile("account-b", "trial", "https://trial.example.test");
                TenantProfile c = Profile("account-a", "other", "https://other.example.test");
                TenantScope scopeA = new TenantScope(a, root, installation), again = new TenantScope(a, root, installation),
                    scopeB = new TenantScope(b, root, installation), scopeC = new TenantScope(c, root, installation);
                Check(scopeA.Root != scopeB.Root && scopeA.Root != scopeC.Root && scopeA.BrowserRoot != scopeB.BrowserRoot &&
                    scopeA.BackendRoot != scopeB.BackendRoot && scopeA.BackendRoot.StartsWith(scopeA.Root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase),
                    "accounts-and-instances-have-isolated-browser-backend-snapshot-roots", passed);
                Check(scopeA.InstallationId == again.InstallationId && scopeA.InstallationId != installation && scopeA.InstallationId != scopeB.InstallationId,
                    "tenant-installation-stable-and-distinct-from-original", passed);
                Check(scopeA.SelectOrcaBrowser(saved) == again.SelectOrcaBrowser(saved) &&
                    scopeA.SelectOrcaBrowser(saved) != scopeB.SelectOrcaBrowser(saved) &&
                    scopeA.SelectOrcaBrowser(saved) != scopeC.SelectOrcaBrowser(saved) &&
                    scopeA.SelectOrcaBrowser(null) != scopeA.SelectOrcaBrowser(null),
                    "orca-remembered-browser-stable-across-restart-and-isolated-from-fresh-logins", passed);
                // Actual v2.4.0 record: DPAPI ciphertext containing a token without a browser ID.
                string legacyFile = Path.Combine(root, "account-session.bin");
                File.Delete(Path.Combine(root, "account-signed-out"));
                File.WriteAllBytes(legacyFile, ProtectedData.Protect(Encoding.UTF8.GetBytes(secret),
                    Encoding.UTF8.GetBytes("OrcaWorkbench.account.v1\n" + publicConfig.authOrigin + "\n" + installation), DataProtectionScope.CurrentUser));
                var legacyRecord = sessions.Load();
                Check(legacyRecord.SessionToken == secret && legacyRecord.BrowserId == null, "orca-reads-v240-remembered-login", passed);
                string prior = CreateLegacyBrowser(scopeA, legacyRecord.CreatedUtc.AddDays(-1));
                Check(scopeA.SelectOrcaBrowser(legacyRecord) != prior, "orca-drops-profiles-predating-remembered-login", passed);
                string latest = CreateLegacyBrowser(scopeA, legacyRecord.CreatedUtc.AddMinutes(2));
                Check(scopeA.SelectOrcaBrowser(legacyRecord) == latest, "orca-adopts-latest-initialized-profile-for-legacy-login", passed);
                sessions.Save(secret, Path.GetFileName(latest));
                CreateLegacyBrowser(scopeA, legacyRecord.CreatedUtc.AddMinutes(3));
                Check(scopeA.SelectOrcaBrowser(sessions.Load()) == latest, "orca-pinned-profile-never-rescans-after-upgrade", passed);
                a.legacyDeviceScope = true; a.legacyBuildId = "original-build";
                TenantScope legacy = new TenantScope(a, root, installation);
                Check(legacy.InstallationId == installation && legacy.BackendRoot == LocalBackend.DefaultRoot(),
                    "original-pc-data-only-used-with-server-legacy-scope", passed);
                a.legacyDeviceScope = false; a.origin = "https://trial.example.test/path";
                bool refused = false;
                try { a.Configuration(); } catch (SafeFailure) { refused = true; }
                Check(refused, "profile-rejects-non-root-origin", passed);
                a = Profile("account-a", "trial", "https://trial.example.test"); a.accountId = "../../other";
                TenantScope traversal = new TenantScope(a, root, installation);
                Check(traversal.Root.StartsWith(Path.Combine(root, "accounts") + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase),
                    "untrusted-profile-ids-never-form-path-segments", passed);
                ApiChecks(passed).GetAwaiter().GetResult();
                InventoryRelayChecks(root, passed).GetAwaiter().GetResult();
                RefreshChecks(passed).GetAwaiter().GetResult();
            }
            finally { try { if (Directory.Exists(root)) Directory.Delete(root, true); } catch { } }
        }
        private static string CreateLegacyBrowser(TenantScope scope, DateTime createdUtc)
        {
            string path = scope.SelectOrcaBrowser(null);
            Directory.CreateDirectory(Path.Combine(path, "EBWebView", "Default", "Local Storage", "leveldb"));
            File.WriteAllText(Path.Combine(path, "EBWebView", "Local State"), "{}");
            Directory.SetCreationTimeUtc(path, createdUtc);
            return path;
        }

        private static async Task ApiChecks(List<string> passed)
        {
            TenantReply reply = new TenantReply { ok = true, sessionToken = "offline-session-test-token-123456", expiresAt = DateTimeOffset.UtcNow.AddDays(30).ToString("O"),
                profile = Profile("one", "trial", "https://trial.example.test") };
            FakeHandler handler = new FakeHandler { Status = HttpStatusCode.OK, Response = Json.Write(reply) };
            using (TenantAuthClient api = new TenantAuthClient("https://auth.example.test", handler))
            {
                TenantReply login = await api.Login("example-user", "offline-password-only", "app-installation", CancellationToken.None);
                Dictionary<string, object> body = Json.Read<Dictionary<string, object>>(handler.Body);
                Check(handler.Url == "https://auth.example.test/_tenant/login" && (string)body["installationId"] == "app-installation" &&
                    (string)body["password"] == "offline-password-only" && login.profile.Configuration().invite == reply.profile.accessToken,
                    "login-request-contract-and-limited-access-compatibility", passed);
                await api.Session(login.sessionToken, "app-installation", CancellationToken.None);
                Check(handler.Url.EndsWith("/_tenant/session", StringComparison.Ordinal) && handler.Body.IndexOf("password", StringComparison.Ordinal) < 0,
                    "session-refresh-never-resends-password", passed);
                handler.Status = HttpStatusCode.Unauthorized; handler.Response = "secret-server-message-never-display";
                bool expired = false;
                try { await api.Session(reply.sessionToken, "app-installation", CancellationToken.None); } catch (TenantSessionExpired) { expired = true; }
                Check(expired, "revoked-session-requires-new-login", passed);
                bool safe = false;
                try { await api.Login("user", "password", "app-installation", CancellationToken.None); }
                catch (SafeFailure failure) { safe = failure.Message.IndexOf("secret", StringComparison.Ordinal) < 0 && failure.Message.IndexOf("账号", StringComparison.Ordinal) >= 0; }
                Check(safe, "login-errors-never-display-server-body", passed);
                handler.Status = HttpStatusCode.OK; handler.Response = new string('x', 65537);
                bool bounded = false;
                try { await api.Session(reply.sessionToken, "app-installation", CancellationToken.None); } catch (SafeFailure) { bounded = true; }
                Check(bounded, "login-response-size-bounded", passed);
                await api.Logout(reply.sessionToken, "app-installation");
                Check(handler.Url.EndsWith("/_tenant/logout", StringComparison.Ordinal) && handler.Body.IndexOf("password", StringComparison.Ordinal) < 0,
                    "logout-contract-never-sends-password", passed);
            }
        }
        private static TenantProfile Profile(string account, string instance, string origin)
        { return new TenantProfile { accountId = account, instanceId = instance, origin = origin, displayName = "Offline", accessToken = "offline-limited-access-test-token", accessExpiresAt = DateTimeOffset.UtcNow.AddHours(24).ToString("O") }; }

        private static async Task InventoryRelayChecks(string root, List<string> passed)
        {
            string backend = Path.Combine(root, "backend-fixture");
            string t3 = Path.Combine(backend, "channels", "t3");
            Directory.CreateDirectory(t3);
            const string orcaId = "1A3D5F7A-8B90-4ABC-9234-567890ABCDEF";
            const string t3Id = "2af8095492ac4605ac872d79ffabf906";
            const string orcaHash = "60f6e3e04b0050703924a5dff61c70b666b84de786bea4eabd89353a177f06ae";
            const string t3Hash = "db70c4e561f39a0ea560507610eae19e268ab512fb5a4e32839e03ae14b7db2c";
            const string privateValue = "metadata-fixture-not-an-installation";
            string settings = Path.Combine(backend, "settings.json");
            string t3Settings = Path.Combine(t3, "settings.json");
            File.WriteAllText(settings, Json.Write(new { installation_id = orcaId, ignored = privateValue }));
            File.WriteAllText(t3Settings, Json.Write(new { installation_id = t3Id }));

            const string origin = "https://auth.example.test";
            TenantProfile profile = Profile("owner", "personal", origin);
            profile.legacyDeviceScope = true;
            profile.legacyBuildId = "offline-legacy";
            profile.canViewInstanceInventory = true;
            profile.workbenches = new[] {
                new TenantWorkbench { id = "orca", kind = "orca", localChannel = "orca", origin = origin },
                new TenantWorkbench { id = "t3", kind = "t3", localChannel = "t3", origin = origin }
            };
            TenantReply reply = new TenantReply {
                ok = true, sessionToken = "offline-session-test-token-123456",
                expiresAt = DateTimeOffset.UtcNow.AddDays(30).ToString("O"), profile = profile
            };
            FakeHandler handler = new FakeHandler { Status = HttpStatusCode.OK, Response = Json.Write(reply) };
            using (TenantAuthClient api = new TenantAuthClient(origin, handler))
            {
                await api.Login("owner", "offline-only", "offline-installation", CancellationToken.None);
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-login-omits-host-identity", passed);
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None);
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-remembered-session-check-omits-host-identity", passed);
                TenantProfile trial = Profile("guest", "trial", origin);
                trial.canViewInstanceInventory = true;
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None, trial, backend);
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-trial-omits-host-identity", passed);
                profile.canViewInstanceInventory = false;
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None, profile, backend);
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-unprivileged-legacy-omits-host-identity", passed);

                profile.canViewInstanceInventory = true;
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None, profile, backend);
                var payload = Json.Read<Dictionary<string, object>>(handler.Body);
                Check(handler.OrcaHash == orcaHash && handler.T3Hash == t3Hash &&
                    payload.Count == 2 && (string)payload["installationId"] == "offline-installation" &&
                    (string)payload["sessionToken"] == reply.sessionToken && !handler.Body.Contains(privateValue),
                    "inventory-authorized-headers-use-only-canonical-hashes-and-preserve-body", passed);

                File.WriteAllText(t3Settings, "invalid-settings");
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None, profile, backend);
                Check(handler.OrcaHash == orcaHash && handler.T3Hash == null, "inventory-orca-observation-survives-corrupt-t3-metadata", passed);
                File.WriteAllText(t3Settings, Json.Write(new { installation_id = orcaId }));
                await api.Session(reply.sessionToken, "offline-installation", CancellationToken.None, profile, backend);
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-repeated-channel-uuid-omits-ambiguous-observation", passed);
                await api.Logout(reply.sessionToken, "offline-installation");
                Check(handler.OrcaHash == null && handler.T3Hash == null, "inventory-logout-omits-host-identity", passed);
            }
        }

        private static async Task RefreshChecks(List<string> passed)
        {
            DateTimeOffset now = DateTimeOffset.UtcNow;
            TenantRefreshSchedule schedule = new TenantRefreshSchedule(() => now);
            TenantReply session = new TenantReply { ok = true, sessionToken = "offline-old-session-token-123456", expiresAt = now.AddDays(30).ToString("O"),
                profile = Profile("one", "trial", "https://trial.example.test") };
            session.profile.accessExpiresAt = now.AddMinutes(11).ToString("O");
            Check(schedule.Evaluate(session) == TenantRefreshDecision.Skip, "access-refresh-skips-outside-ten-minute-window", passed);
            session.profile.accessExpiresAt = now.AddMinutes(10).ToString("O");
            Check(schedule.Evaluate(session) == TenantRefreshDecision.RefreshAccess, "access-refresh-due-ten-minutes-before-expiry", passed);
            schedule.Attempted(); now = now.AddSeconds(59);
            Check(schedule.Evaluate(session) == TenantRefreshDecision.Skip, "access-refresh-failure-does-not-retry-every-tick", passed);
            now = now.AddSeconds(1);
            Check(schedule.Evaluate(session) == TenantRefreshDecision.RefreshAccess, "access-refresh-retries-after-one-minute", passed);
            session.profile.accessExpiresAt = now.AddSeconds(-1).ToString("O");
            Check(schedule.Evaluate(session) == TenantRefreshDecision.RefreshAccess, "expired-access-can-refresh-while-long-session-remains-valid", passed);
            session.expiresAt = now.ToString("O"); schedule.Attempted();
            Check(schedule.Evaluate(session) == TenantRefreshDecision.SessionExpired, "true-session-expiry-is-not-hidden-by-retry-cooldown", passed);
            session.expiresAt = now.AddDays(30).ToString("O");
            TenantReply fresh = new TenantReply { ok = true, sessionToken = "offline-new-session-token-123456", expiresAt = session.expiresAt,
                profile = Profile("one", "trial", "https://trial.example.test") };
            fresh.profile.accessExpiresAt = now.AddHours(24).ToString("O");
            int generation = 3;
            TenantReply result = await TenantRefresh.FetchCurrent(session, () => Task.FromResult(fresh), () => generation == 3, CancellationToken.None);
            Check(result == fresh && schedule.Evaluate(result) == TenantRefreshDecision.Skip,
                "successful-access-refresh-preserves-identity-and-stops-background-http", passed);

            TaskCompletionSource<TenantReply> delayed = new TaskCompletionSource<TenantReply>();
            string persisted = session.sessionToken;
            Task<TenantReply> pending = TenantRefresh.FetchCurrent(session, () => delayed.Task, () => generation == 3, CancellationToken.None);
            generation++; // Logout invalidates immediately, even before its cleanup awaits finish.
            delayed.SetResult(fresh);
            bool cancelled = false;
            try { persisted = (await pending).sessionToken; } catch (OperationCanceledException) { cancelled = true; }
            Check(cancelled && persisted == session.sessionToken, "late-refresh-after-logout-cannot-persist-or-restore-old-account", passed);

            using (CancellationTokenSource logout = new CancellationTokenSource())
            {
                delayed = new TaskCompletionSource<TenantReply>();
                pending = TenantRefresh.FetchCurrent(session, () => delayed.Task, () => true, logout.Token);
                logout.Cancel(); delayed.SetResult(fresh); // Deliberately cancellation-ignoring transport.
                cancelled = false;
                try { await pending; } catch (OperationCanceledException) { cancelled = true; }
                Check(cancelled, "refresh-transport-cannot-ignore-logout-cancellation", passed);
            }
        }
        private static void Check(bool condition, string name, List<string> passed)
        { if (!condition) throw new InvalidOperationException(name); passed.Add(name); }
        private sealed class FakeHandler : HttpMessageHandler
        {
            public HttpStatusCode Status; public string Response, Url, Body, OrcaHash, T3Hash;
            protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
            {
                Url = request.RequestUri.AbsoluteUri; Body = await request.Content.ReadAsStringAsync();
                OrcaHash = request.Headers.TryGetValues(InventoryRelayBinding.OrcaHeader, out var orca) ? orca.Single() : null;
                T3Hash = request.Headers.TryGetValues(InventoryRelayBinding.T3Header, out var t3) ? t3.Single() : null;
                return new HttpResponseMessage(Status) { Content = new StringContent(Response, Encoding.UTF8, "application/json") };
            }
        }
    }
}
