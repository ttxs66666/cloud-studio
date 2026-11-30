using System;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal enum TenantRefreshDecision { Skip, RefreshAccess, SessionExpired }

    // The timer polls locally; only the expiry window and retry deadline can
    // authorize an HTTP refresh. A failed network request does not end a login.
    internal sealed class TenantRefreshSchedule
    {
        private readonly Func<DateTimeOffset> clock;
        private DateTimeOffset nextAttempt = DateTimeOffset.MinValue;
        public TenantRefreshSchedule(Func<DateTimeOffset> now = null)
        { clock = now ?? (() => DateTimeOffset.UtcNow); }
        public TenantRefreshDecision Evaluate(TenantReply session)
        {
            DateTimeOffset now = clock(), sessionExpiry, accessExpiry;
            if (session == null || !PairingData.TryReadExpiry(session.expiresAt, out sessionExpiry) || sessionExpiry <= now)
                return TenantRefreshDecision.SessionExpired;
            if (now < nextAttempt) return TenantRefreshDecision.Skip;
            if (session.profile == null || !PairingData.TryReadExpiry(session.profile.accessExpiresAt, out accessExpiry) || accessExpiry <= now.AddMinutes(10))
                return TenantRefreshDecision.RefreshAccess;
            return TenantRefreshDecision.Skip;
        }
        public void Attempted() { nextAttempt = clock().AddMinutes(1); }
        public void Reset() { nextAttempt = DateTimeOffset.MinValue; }
    }

    internal static class TenantRefresh
    {
        public static async Task<TenantReply> FetchCurrent(TenantReply previous, Func<Task<TenantReply>> fetch,
            Func<bool> stillCurrent, CancellationToken cancellation)
        {
            TenantReply reply = await fetch();
            // Even a transport that completes after cancellation may not restore
            // the old account or persist its token after logout has started.
            cancellation.ThrowIfCancellationRequested();
            if (!stillCurrent()) throw new OperationCanceledException();
            TenantProfile old = previous.profile, next = reply.profile;
            if (old.accountId != next.accountId || old.instanceId != next.instanceId || old.origin != next.origin ||
                old.legacyDeviceScope != next.legacyDeviceScope || old.legacyBuildId != next.legacyBuildId || old.HasT3 != next.HasT3)
                throw new TenantSessionExpired();
            return reply;
        }
    }
}
