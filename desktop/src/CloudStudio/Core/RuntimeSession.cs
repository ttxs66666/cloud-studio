// Cloud Studio runtime session controller.
// Lease, heartbeat and disconnect fencing for the workbench web session.
using System;
using System.Collections.Generic;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal interface IRuntimeTransport
    {
        Task<LaunchReply> LaunchRuntime(string installationId, string sessionId, bool reset, CancellationToken token);
        Task<LaunchReply> Heartbeat(string installationId, string sessionId, CancellationToken token);
        Task<LaunchReply> Disconnect(string installationId, string sessionId, CancellationToken token);
    }

    internal enum RuntimePhase { Idle, Connecting, Connected, Disconnecting, Disconnected, Uncertain, Expired, ExpiredUnconfirmed, Superseded }
    internal enum DisconnectOutcome { Confirmed, Unconfirmed, Superseded, NoSession }

    internal sealed class RuntimeSnapshot
    {
        public RuntimePhase Phase;
        public int RemainingSeconds;
        public bool CanDisconnect;
    }

    internal sealed class RuntimeLaunchResult
    {
        public string SessionId;
        public LaunchReply Reply;
    }

    // No browser, files, timers, or global network changes live here. Every async
    // completion must still own its attempt before it can change runtime state.
    internal sealed class RuntimeSession : IDisposable
    {
        private sealed class Attempt
        {
            public readonly string Id = Guid.NewGuid().ToString("N");
            public readonly CancellationTokenSource Cancellation = new CancellationTokenSource();
            public bool Stopped;
            public bool HeartbeatPending;
            public DateTimeOffset NextHeartbeat;
            public DateTimeOffset MayExpireAt;
            public Task<DisconnectOutcome> StopTask;
        }
        private readonly object gate = new object();
        private readonly IRuntimeTransport transport;
        private readonly string installationId;
        private readonly Func<DateTimeOffset> clock;
        private Attempt attempt;
        private RuntimePhase phase = RuntimePhase.Idle;
        private bool closing;

        public RuntimeSession(IRuntimeTransport api, string installation, Func<DateTimeOffset> now = null)
        { transport = api; installationId = installation; clock = now ?? delegate { return DateTimeOffset.UtcNow; }; }

        public RuntimeSnapshot Snapshot
        {
            get
            {
                lock (gate)
                {
                    int remaining = attempt == null ? 0 : Math.Max(0, (int)Math.Ceiling((attempt.MayExpireAt - clock()).TotalSeconds));
                    return new RuntimeSnapshot { Phase = phase, RemainingSeconds = remaining,
                        CanDisconnect = attempt != null && (phase == RuntimePhase.Connecting || phase == RuntimePhase.Connected ||
                            phase == RuntimePhase.Uncertain || phase == RuntimePhase.ExpiredUnconfirmed) };
                }
            }
        }

        public bool CanOpen(string sessionId)
        {
            lock (gate) return !closing && attempt != null && !attempt.Stopped && attempt.Id == sessionId && phase == RuntimePhase.Connected;
        }

        public async Task<RuntimeLaunchResult> ConnectAsync(bool reset, bool emptyBrowser = false)
        {
            Attempt active;
            Exception launchFailure = null;
            lock (gate)
            {
                if (closing || phase == RuntimePhase.Connecting || (attempt != null && attempt.StopTask != null && !attempt.StopTask.IsCompleted)) return null;
                if (phase == RuntimePhase.Connected && attempt != null && !attempt.Stopped && !reset)
                    active = attempt; // Opening the same live connection is not a new connection.
                else
                {
                    if (attempt != null) { attempt.Stopped = true; attempt.Cancellation.Cancel(); }
                    active = new Attempt(); attempt = active;
                }
                phase = RuntimePhase.Connecting;
                active.MayExpireAt = clock().AddSeconds(65);
            }
            try
            {
                LaunchReply reply = await transport.LaunchRuntime(installationId, active.Id, reset, active.Cancellation.Token).ConfigureAwait(false);
                if (emptyBrowser && !reset && reply != null && reply.ok && reply.connected == true && reply.claimed == true)
                {
                    // The broker kept an already redeemed pairing; this new local browser has no copy.
                    active.Cancellation.Token.ThrowIfCancellationRequested();
                    reply = await transport.LaunchRuntime(installationId, active.Id, true, active.Cancellation.Token).ConfigureAwait(false);
                }
                lock (gate)
                {
                    if (closing || attempt != active || active.Stopped) return null;
                    if (reply == null || !reply.ok || reply.connected != true || reply.leaseSeconds <= 0 || reply.leaseSeconds > 60)
                        throw new SafeFailure("服务器未确认本机连接，请联系提供者检查服务版本。");
                    phase = RuntimePhase.Connected;
                    active.NextHeartbeat = clock().AddSeconds(15);
                    active.MayExpireAt = clock().AddSeconds(reply.leaseSeconds + 5);
                    return new RuntimeLaunchResult { SessionId = active.Id, Reply = reply };
                }
            }
            catch (Exception failure)
            {
                lock (gate)
                {
                    if (closing || attempt != active || active.Stopped) return null;
                    phase = RuntimePhase.Uncertain;
                    active.MayExpireAt = clock().AddSeconds(65);
                }
                launchFailure = failure;
            }
            // A failed response may follow server-side session creation. Stop that
            // exact attempt as well; if this cannot be confirmed the state stays
            // Uncertain rather than claiming disconnection.
            await StopAttempt(active).ConfigureAwait(false);
            throw launchFailure;
        }

        public async Task TickAsync()
        {
            Attempt active;
            lock (gate)
            {
                active = attempt;
                if (active == null || closing) return;
                if ((phase == RuntimePhase.Uncertain || phase == RuntimePhase.Connected) && clock() >= active.MayExpireAt)
                {
                    phase = RuntimePhase.ExpiredUnconfirmed; active.Stopped = true; active.Cancellation.Cancel();
                    return;
                }
                if (phase != RuntimePhase.Connected || active.Stopped || active.HeartbeatPending || clock() < active.NextHeartbeat) return;
                active.HeartbeatPending = true;
                active.NextHeartbeat = clock().AddSeconds(15);
            }
            try
            {
                LaunchReply reply = await transport.Heartbeat(installationId, active.Id, active.Cancellation.Token).ConfigureAwait(false);
                lock (gate)
                {
                    if (attempt != active || active.Stopped || closing || phase != RuntimePhase.Connected) return;
                    if (reply == null || !reply.ok || !reply.connected.HasValue || reply.leaseSeconds <= 0 || reply.leaseSeconds > 60)
                        throw new SafeFailure("本机连接续租未获确认。");
                    if (reply.connected == false)
                    {
                        phase = RuntimePhase.Expired; active.Stopped = true; active.Cancellation.Cancel();
                    }
                    else
                    {
                        active.MayExpireAt = clock().AddSeconds(reply.leaseSeconds + 5);
                        phase = RuntimePhase.Connected;
                    }
                }
            }
            catch (SafeFailure failure)
            {
                lock (gate)
                {
                    if (attempt != active || active.Stopped || closing) return;
                    phase = failure.SessionConflict ? RuntimePhase.Superseded : RuntimePhase.Uncertain;
                    active.Stopped = true; active.Cancellation.Cancel();
                    active.MayExpireAt = clock().AddSeconds(65);
                }
            }
            catch
            {
                lock (gate)
                {
                    if (attempt != active || active.Stopped || closing) return;
                    phase = RuntimePhase.Uncertain; active.Stopped = true; active.Cancellation.Cancel();
                    active.MayExpireAt = clock().AddSeconds(65);
                }
            }
            finally { lock (gate) active.HeartbeatPending = false; }
        }

        public Task<DisconnectOutcome> DisconnectAsync()
        {
            Attempt active;
            lock (gate) active = attempt;
            return active == null ? Task.FromResult(DisconnectOutcome.NoSession) : StopAttempt(active);
        }
        private Task<DisconnectOutcome> StopAttempt(Attempt active)
        {
            TaskCompletionSource<DisconnectOutcome> completion;
            lock (gate)
            {
                if (active.StopTask != null && !active.StopTask.IsCompleted) return active.StopTask;
                if (attempt == active && phase == RuntimePhase.Disconnected) return Task.FromResult(DisconnectOutcome.Confirmed);
                // Mark stopped before cancelling or starting HTTP. Neither a late
                // launch nor a late heartbeat may reopen the browser or renew again.
                active.Stopped = true;
                if (attempt == active) phase = RuntimePhase.Disconnecting;
                completion = new TaskCompletionSource<DisconnectOutcome>();
                active.StopTask = completion.Task;
            }
            active.Cancellation.Cancel();
            Task ignored = CompleteDisconnect(active, completion);
            return completion.Task;
        }

        private async Task CompleteDisconnect(Attempt active, TaskCompletionSource<DisconnectOutcome> completion)
        {
            DisconnectOutcome outcome = DisconnectOutcome.Unconfirmed;
            try
            {
                using (CancellationTokenSource deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5)))
                {
                    Task<LaunchReply> pending = transport.Disconnect(installationId, active.Id, deadline.Token);
                    Task finished = await Task.WhenAny(pending, Task.Delay(TimeSpan.FromSeconds(5))).ConfigureAwait(false);
                    if (finished == pending)
                    {
                        LaunchReply reply = await pending.ConfigureAwait(false);
                        if (reply != null && reply.ok && reply.connected == false) outcome = DisconnectOutcome.Confirmed;
                    }
                    else
                    {
                        deadline.Cancel();
                        // Observe a possible late fault without granting it any state authority.
                        Task observed = pending.ContinueWith(delegate(Task<LaunchReply> late) { Exception ignoredFailure = late.Exception; },
                            CancellationToken.None, TaskContinuationOptions.OnlyOnFaulted, TaskScheduler.Default);
                    }
                }
            }
            catch (SafeFailure failure) { if (failure.SessionConflict) outcome = DisconnectOutcome.Superseded; }
            catch { }
            lock (gate)
            {
                if (attempt == active)
                {
                    phase = outcome == DisconnectOutcome.Confirmed ? RuntimePhase.Disconnected :
                        outcome == DisconnectOutcome.Superseded ? RuntimePhase.Superseded : RuntimePhase.Uncertain;
                    active.MayExpireAt = clock().AddSeconds(outcome == DisconnectOutcome.Confirmed ? 0 : 65);
                }
            }
            completion.TrySetResult(outcome);
        }

        public void BeginClosing() { lock (gate) closing = true; }
        public void Dispose()
        {
            lock (gate)
            {
                closing = true;
                if (attempt != null) { attempt.Stopped = true; attempt.Cancellation.Cancel(); }
            }
        }
    }

    internal static class RuntimeSessionTests
    {
        private sealed class FakeTransport : IRuntimeTransport
        {
            public int Launches, Heartbeats, Disconnects;
            public readonly List<string> Sessions = new List<string>();
            public readonly List<bool> Resets = new List<bool>();
            public Func<CancellationToken, Task<LaunchReply>> LaunchHandler;
            public Func<CancellationToken, Task<LaunchReply>> HeartbeatHandler;
            public Func<CancellationToken, Task<LaunchReply>> DisconnectHandler;
            public Task<LaunchReply> LaunchRuntime(string installation, string session, bool reset, CancellationToken token)
            { Launches++; Sessions.Add(session); Resets.Add(reset); return LaunchHandler == null ? Task.FromResult(Connected()) : LaunchHandler(token); }
            public Task<LaunchReply> Heartbeat(string installation, string session, CancellationToken token)
            { Heartbeats++; return HeartbeatHandler == null ? Task.FromResult(Connected()) : HeartbeatHandler(token); }
            public Task<LaunchReply> Disconnect(string installation, string session, CancellationToken token)
            { Disconnects++; return DisconnectHandler == null ? Task.FromResult(Stopped()) : DisconnectHandler(token); }
        }
        private static LaunchReply Connected() { return new LaunchReply { ok = true, connected = true, leaseSeconds = 60 }; }
        private static LaunchReply Stopped() { return new LaunchReply { ok = true, connected = false, leaseSeconds = 60 }; }
        private static Task<LaunchReply> Fault(Exception failure)
        { TaskCompletionSource<LaunchReply> result = new TaskCompletionSource<LaunchReply>(); result.SetException(failure); return result.Task; }
        private static void Assert(bool condition, string name, List<string> passed)
        { if (!condition) throw new InvalidOperationException(); passed.Add(name); }

        public static void Run(List<string> passed)
        {
            DateTimeOffset now = new DateTimeOffset(2026, 11, 18, 12, 0, 0, TimeSpan.Zero);
            FakeTransport api = new FakeTransport();
            foreach (bool empty in new[] { true, false })
            foreach (bool claimed in new[] { true, false })
            {
                var transport = new FakeTransport();
                transport.LaunchHandler = delegate
                {
                    LaunchReply reply = Connected(); reply.claimed = claimed && transport.Launches == 1;
                    return Task.FromResult(reply);
                };
                using (var client = new RuntimeSession(transport, "offline-installation"))
                {
                    var result = client.ConnectAsync(false, empty).GetAwaiter().GetResult();
                    bool renew = empty && claimed;
                    Assert(client.CanOpen(result.SessionId) && !transport.Resets[0] &&
                        transport.Launches == (renew ? 2 : 1) &&
                        (!renew || (transport.Resets[1] && transport.Sessions[0] == transport.Sessions[1])),
                        "orca-pair-on-empty-profile-only-if-already-claimed-" + empty + "-" + claimed, passed);
                }
            }
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation", delegate { return now; }))
            {
                RuntimeLaunchResult first = session.ConnectAsync(false).GetAwaiter().GetResult();
                Guid parsed;
                Assert(first != null && Guid.TryParseExact(first.SessionId, "N", out parsed) && session.CanOpen(first.SessionId), "runtime-launch-session-confirmed-before-browser", passed);
                now = now.AddSeconds(14); session.TickAsync().GetAwaiter().GetResult();
                Assert(api.Heartbeats == 0, "no-heartbeat-before-15-seconds", passed);
                now = now.AddSeconds(1); session.TickAsync().GetAwaiter().GetResult();
                Assert(api.Heartbeats == 1 && session.Snapshot.Phase == RuntimePhase.Connected, "heartbeat-renews-at-15-seconds", passed);
                RuntimeLaunchResult same = session.ConnectAsync(false).GetAwaiter().GetResult();
                Assert(same.SessionId == first.SessionId && api.Launches == 2, "opening-live-workbench-reuses-current-session", passed);
                Assert(session.DisconnectAsync().GetAwaiter().GetResult() == DisconnectOutcome.Confirmed && !session.CanOpen(first.SessionId), "manual-disconnect-confirmed-without-revoke", passed);
                now = now.AddSeconds(90); session.TickAsync().GetAwaiter().GetResult();
                Assert(api.Heartbeats == 1, "no-heartbeats-after-manual-disconnect", passed);
                RuntimeLaunchResult second = session.ConnectAsync(false).GetAwaiter().GetResult();
                Assert(second != null && second.SessionId != first.SessionId && session.CanOpen(second.SessionId), "reconnect-uses-new-session", passed);
            }
            TaskCompletionSource<LaunchReply> lateLaunch = new TaskCompletionSource<LaunchReply>();
            api = new FakeTransport { LaunchHandler = delegate { return lateLaunch.Task; } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                Task<RuntimeLaunchResult> connecting = session.ConnectAsync(false);
                Assert(session.ConnectAsync(false).GetAwaiter().GetResult() == null && api.Launches == 1, "concurrent-launches-deduplicated", passed);
                session.DisconnectAsync().GetAwaiter().GetResult();
                lateLaunch.SetResult(Connected());
                Assert(connecting.GetAwaiter().GetResult() == null && session.Snapshot.Phase == RuntimePhase.Disconnected, "late-launch-cannot-revive-disconnected-session", passed);
            }
            lateLaunch = new TaskCompletionSource<LaunchReply>();
            api = new FakeTransport { LaunchHandler = delegate { return lateLaunch.Task; } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                Task<RuntimeLaunchResult> old = session.ConnectAsync(false);
                session.DisconnectAsync().GetAwaiter().GetResult();
                api.LaunchHandler = null;
                RuntimeLaunchResult newer = session.ConnectAsync(false).GetAwaiter().GetResult();
                lateLaunch.SetResult(Connected());
                Assert(old.GetAwaiter().GetResult() == null && session.CanOpen(newer.SessionId), "old-launch-result-cannot-change-new-session", passed);
            }
            TaskCompletionSource<LaunchReply> lateHeartbeat = new TaskCompletionSource<LaunchReply>();
            api = new FakeTransport { HeartbeatHandler = delegate { return lateHeartbeat.Task; } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation", delegate { return now; }))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult(); now = now.AddSeconds(15);
                Task pending = session.TickAsync();
                session.DisconnectAsync().GetAwaiter().GetResult(); lateHeartbeat.SetResult(Connected()); pending.GetAwaiter().GetResult();
                Assert(session.Snapshot.Phase == RuntimePhase.Disconnected, "late-heartbeat-cannot-revive-disconnected-session", passed);
            }
            api = new FakeTransport { HeartbeatHandler = delegate { return Fault(new HttpRequestException("offline")); } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation", delegate { return now; }))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult(); now = now.AddSeconds(15); session.TickAsync().GetAwaiter().GetResult();
                Assert(session.Snapshot.Phase == RuntimePhase.Uncertain, "failed-heartbeat-does-not-claim-disconnected", passed);
                now = now.AddSeconds(66); session.TickAsync().GetAwaiter().GetResult();
                Assert(session.Snapshot.Phase == RuntimePhase.ExpiredUnconfirmed && api.Launches == 1 && api.Heartbeats == 1, "heartbeat-failure-never-auto-reconnects", passed);
            }
            api = new FakeTransport { HeartbeatHandler = delegate { return Fault(new SafeFailure("stale", true)); } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation", delegate { return now; }))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult(); now = now.AddSeconds(15); session.TickAsync().GetAwaiter().GetResult();
                Assert(session.Snapshot.Phase == RuntimePhase.Superseded, "stale-heartbeat-stops-old-session", passed);
            }
            api = new FakeTransport { HeartbeatHandler = delegate { return Task.FromResult(Stopped()); } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation", delegate { return now; }))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult(); now = now.AddSeconds(15); session.TickAsync().GetAwaiter().GetResult();
                Assert(session.Snapshot.Phase == RuntimePhase.Expired && !session.Snapshot.CanDisconnect, "paused-heartbeat-response-never-revives-session", passed);
            }
            api = new FakeTransport { DisconnectHandler = delegate { return Fault(new HttpRequestException("offline")); } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult();
                Assert(session.DisconnectAsync().GetAwaiter().GetResult() == DisconnectOutcome.Unconfirmed && session.Snapshot.Phase == RuntimePhase.Uncertain, "failed-disconnect-remains-unconfirmed", passed);
                session.BeginClosing();
                Assert(session.ConnectAsync(false).GetAwaiter().GetResult() == null, "closing-rejects-new-launch", passed);
            }
            api = new FakeTransport { LaunchHandler = delegate { return Fault(new HttpRequestException("server-may-have-created-session")); } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                bool failed = false;
                try { session.ConnectAsync(false).GetAwaiter().GetResult(); } catch (HttpRequestException) { failed = true; }
                Assert(failed && api.Disconnects == 1 && session.Snapshot.Phase == RuntimePhase.Disconnected, "failed-launch-cleans-up-possibly-created-session", passed);
            }
            TaskCompletionSource<LaunchReply> pendingStop = new TaskCompletionSource<LaunchReply>();
            api = new FakeTransport { DisconnectHandler = delegate { return pendingStop.Task; } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult();
                Task<DisconnectOutcome> one = session.DisconnectAsync(), two = session.DisconnectAsync();
                Assert(Object.ReferenceEquals(one, two) && api.Disconnects == 1, "concurrent-disconnects-share-one-request", passed);
                pendingStop.SetResult(Stopped()); one.GetAwaiter().GetResult();
            }
            pendingStop = new TaskCompletionSource<LaunchReply>();
            api = new FakeTransport { DisconnectHandler = delegate { return pendingStop.Task; } };
            using (RuntimeSession session = new RuntimeSession(api, "offline-installation"))
            {
                session.ConnectAsync(false).GetAwaiter().GetResult();
                DateTimeOffset started = DateTimeOffset.UtcNow;
                DisconnectOutcome outcome = session.DisconnectAsync().GetAwaiter().GetResult();
                Assert(outcome == DisconnectOutcome.Unconfirmed && (DateTimeOffset.UtcNow - started).TotalSeconds < 7,
                    "disconnect-hard-timeout-even-if-transport-ignores-cancel", passed);
                pendingStop.SetResult(Stopped());
                Assert(session.Snapshot.Phase == RuntimePhase.Uncertain, "late-disconnect-result-does-not-falsely-confirm", passed);
            }
        }
    }
}
