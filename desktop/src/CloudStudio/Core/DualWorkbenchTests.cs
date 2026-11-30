using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal static class DualWorkbenchTests
    {
        private static void Check(bool condition, string name, List<string> passed)
        { if (!condition) throw new Exception(name); passed.Add(name); }
        private const string PairCode = "ABCDEFGHJKLM"; // Synthetic official-shape code; never a live offer.
        private const string OtherPairCode = "23456789NPQR";
        private static TenantProfile Profile()
        {
            return new TenantProfile { accountId = "offline-personal", instanceId = "personal", origin = "https://work.example.test",
                legacyDeviceScope = true, legacyBuildId = "original", accessToken = "offline-access-not-a-real-credential",
                accessExpiresAt = DateTimeOffset.UtcNow.AddHours(1).ToString("O"),
                workbenches = new[] { Workbench("orca"), Workbench("t3") } };
        }
        private static TenantWorkbench Workbench(string id)
        { return new TenantWorkbench { id = id, kind = id, localChannel = id, displayName = id, origin = "https://work.example.test", mobilePairing = true }; }
        public static void Run(List<string> passed)
        {
            TenantProfile profile = Profile();
            Check(profile.HasT3 && profile.Configuration().Ready, "personal-server-entitlement-enables-two-workbenches", passed);
            profile.legacyDeviceScope = false;
            bool rejected = false; try { profile.Configuration(); } catch (SafeFailure) { rejected = true; }
            Check(rejected, "trial-cannot-enable-personal-t3-by-descriptor", passed);
            profile = Profile(); profile.workbenches[1].origin = "https://other.example.test";
            rejected = false; try { profile.Configuration(); } catch (SafeFailure) { rejected = true; }
            Check(rejected, "workbench-origin-must-match-authorized-profile", passed);
            profile = Profile(); profile.workbenches[1].localChannel = "orca";
            rejected = false; try { profile.Configuration(); } catch (SafeFailure) { rejected = true; }
            Check(rejected, "workbench-channel-confusion-rejected", passed);
            profile = Profile(); profile.workbenches[1] = Workbench("orca");
            rejected = false; try { profile.Configuration(); } catch (SafeFailure) { rejected = true; }
            Check(rejected, "duplicate-workbench-entitlement-rejected", passed);
            profile = Profile(); profile.workbenches = null;
            Check(!profile.HasT3 && profile.Configuration().Ready, "legacy-login-profile-remains-single-workbench", passed);
            profile = Profile(); LauncherConfig config = profile.Configuration();
            const string token = PairCode;
            Check(T3LaunchClient.ValidUrl(config, "https://work.example.test/_t3/pair#token=" + token, true) &&
                T3LaunchClient.ValidUrl(config, "https://work.example.test/pair#token=" + token, false), "official-t3-selector-and-mobile-paths-accepted", passed);
            Check(!T3LaunchClient.ValidUrl(config, "https://work.example.test/pair#token=" + token, true) &&
                !T3LaunchClient.ValidUrl(config, "https://work.example.test/_t3/pair#token=" + token, false) &&
                !T3LaunchClient.ValidUrl(config, "https://evil.example.test/pair#token=" + token, false) &&
                !T3LaunchClient.ValidUrl(config, "https://work.example.test/pair?other=true#token=" + token, false) &&
                !T3LaunchClient.ValidUrl(config, "https://work.example.test/pair#token=" + token + "&next=https://evil.test", false),
                "t3-cross-origin-role-and-extra-parameter-urls-rejected", passed);
            PairCodeChecks(config, passed);
            BrowserProfilePathChecks(passed);
            ApiChecks(config, passed).GetAwaiter().GetResult();
            RefreshChecks(passed).GetAwaiter().GetResult();
        }
        private static void BrowserProfilePathChecks(List<string> passed)
        {
            const string dataRoot = @"C:\Users\DemoUser\AppData\Local\CloudStudioData";
            string indexedDbFile = Path.Combine("EBWebView", "Default", "IndexedDB", "https_studio.example.test_0.indexeddb.leveldb", "CURRENT");
            string oldProfile = Path.Combine(dataRoot, "accounts", new string('a', 64), "workbenches", "t3", "WebView2", new string('b', 32), new string('c', 32));
            string first = AppPaths.NewT3WebViewProfile(dataRoot);
            string reconnect = AppPaths.NewT3WebViewProfile(dataRoot);
            string nextAccount = AppPaths.NewT3WebViewProfile(dataRoot);
            Check(Path.Combine(oldProfile, indexedDbFile).Length > 260 && Path.Combine(first, indexedDbFile).Length <= 220,
                "t3-profile-keeps-indexeddb-below-windows-path-limit", passed);
            Check(Path.GetDirectoryName(first) == Path.Combine(dataRoot, "BrowserProfiles", "t3") && !first.Contains("accounts"),
                "t3-profile-does-not-inherit-account-directory-depth", passed);
            Check(first != reconnect, "t3-reinitialization-uses-fresh-browser-profile", passed);
            Check(nextAccount != first && nextAccount != reconnect,
                "t3-account-lifetimes-do-not-reuse-browser-profile", passed);
            Guid profileId;
            Check(Guid.TryParseExact(Path.GetFileName(first), "N", out profileId) && profileId != Guid.Empty,
                "t3-browser-profile-has-independent-random-id", passed);
        }
        private static void PairCodeChecks(LauncherConfig config, List<string> passed)
        {
            string[] invalid = {
                "ABCDEFGHJKL", "ABCDEFGHJKLMN", "ABCDEFGHJKLMNPQR",
                "0BCDEFGHJKLM", "1BCDEFGHJKLM", "IBCDEFGHJKLM", "OBCDEFGHJKLM",
                "aBCDEFGHJKLM", "abcdefghjklm", "ABCDEFGHJKL_", "ABCDEFGHJKL-",
                "%41BCDEFGHJKLM", "%2541BCDEFGHJKLM", "%4aBCDEFGHKLM",
                PairCode + "&token=" + OtherPairCode, PairCode + "&next=other",
                PairCode + "#token=" + OtherPairCode, PairCode + ";extra=other",
                PairCode + "?extra=other", PairCode + " ", ""
            };
            foreach (bool runtime in new[] { true, false })
            {
                string prefix = "https://work.example.test" + (runtime ? "/_t3/pair" : "/pair") + "#token=";
                Check(T3LaunchClient.ValidUrl(config, prefix + PairCode, runtime) &&
                    T3LaunchClient.ValidUrl(config, prefix + OtherPairCode, runtime),
                    "t3-12-character-official-alphabet-" + (runtime ? "runtime" : "mobile"), passed);
                for (int i = 0; i < invalid.Length; i++)
                    Check(!T3LaunchClient.ValidUrl(config, prefix + invalid[i], runtime),
                        "t3-rejects-noncanonical-pair-code-" + (runtime ? "runtime-" : "mobile-") + i, passed);
            }
        }
        private static T3LaunchReply Offer(string runtimeCode = PairCode, string mobileCode = PairCode)
        {
            return new T3LaunchReply { ok = true,
                url = "https://work.example.test/_t3/pair#token=" + runtimeCode,
                pairingUrl = "https://work.example.test/pair#token=" + mobileCode,
                expiresAt = DateTimeOffset.UtcNow.AddMinutes(5).ToString("O") };
        }
        private sealed class Handler : HttpMessageHandler
        {
            public string Body, Authorization, Path, Cookie;
            public HttpStatusCode Status = HttpStatusCode.OK;
            public string RawResponse;
            public T3LaunchReply Response = Offer();
            protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellation)
            {
                Body = request.Content == null ? null : await request.Content.ReadAsStringAsync();
                Authorization = request.Headers.Authorization == null ? null : request.Headers.Authorization.Parameter;
                Path = request.RequestUri.AbsolutePath;
                IEnumerable<string> cookies;
                Cookie = request.Headers.TryGetValues("Cookie", out cookies) ? String.Join("; ", cookies) : null;
                return new HttpResponseMessage(Status) { Content = new StringContent(RawResponse ?? Json.Write(Response)) };
            }
        }
        private static async Task ApiChecks(LauncherConfig config, List<string> passed)
        {
            foreach (string scope in new[] { "runtime", "mobile" })
            {
                Handler handler = new Handler();
                using (T3LaunchClient client = new T3LaunchClient(config, handler))
                {
                    T3LaunchReply reply = await client.Launch("offline-installation", scope, CancellationToken.None);
                    Dictionary<string, object> body = Json.Read<Dictionary<string, object>>(handler.Body);
                    Check(reply.ok && handler.Path == "/_t3/launch" && handler.Authorization == config.invite &&
                        body["scope"] as string == scope && body["installationId"] as string == "offline-installation" &&
                        !handler.Body.Contains(config.invite), "t3-launch-official-12-code-http-success-" + scope, passed);
                    foreach (string invalid in new[] { "ABCDEFGHJKL", "ABCDEFGHJKLMN", "ABCDEFGHJKLMNPQR", "0BCDEFGHJKLM", "%41BCDEFGHJKLM", PairCode + "&token=" + OtherPairCode })
                    {
                        handler.Response = Offer(invalid, invalid);
                        bool rejected = false;
                        try { await client.Launch("offline-installation", scope, CancellationToken.None); }
                        catch (SafeFailure) { rejected = true; }
                        Check(rejected, "t3-launch-http-rejects-invalid-code-" + scope + "-" + passed.Count, passed);
                    }
                    if (scope == "runtime")
                    {
                        handler.Response = Offer(PairCode, OtherPairCode);
                        bool rejected = false;
                        try { await client.Launch("offline-installation", scope, CancellationToken.None); }
                        catch (SafeFailure) { rejected = true; }
                        Check(rejected, "t3-launch-runtime-mobile-token-mismatch-rejected", passed);
                    }
                }
            }
        }
        private static async Task RefreshChecks(List<string> passed)
        {
            TenantReply old = new TenantReply { profile = Profile() }, next = new TenantReply { profile = Profile() };
            next.profile.workbenches = new[] { Workbench("orca") };
            bool rejected = false;
            try { await TenantRefresh.FetchCurrent(old, () => Task.FromResult(next), () => true, CancellationToken.None); }
            catch (TenantSessionExpired) { rejected = true; }
            Check(rejected, "removed-t3-entitlement-revokes-session-instead-of-retaining-channel", passed);
        }
    }
}
