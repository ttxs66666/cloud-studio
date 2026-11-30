using System.Collections.Generic;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    // Server status panel, account profile, account management, and studio provisioning:
    // the page asks, native code calls the account's instance with its access token.
    internal sealed partial class MainForm
    {
        private readonly ServerStatusClient serverStatus = new ServerStatusClient();
        private readonly AccountProfileClient accountProfile = new AccountProfileClient();
        private readonly InstanceInventoryClient instanceInventory = new InstanceInventoryClient();
        private readonly InstanceCreationClient instanceCreation = new InstanceCreationClient();
        private readonly AccountManagementClient accountManagement = new AccountManagementClient();
        private int instanceCreationGeneration = -1;

        private async Task<object> InstanceInventoryAsync()
        {
            RequireAccount();
            int generation = accountGeneration;
            TenantProfile profile = accountSession.profile;
            try
            {
                InstanceInventorySnapshot snapshot = await instanceInventory.GetAsync(profile,
                    () => generation == accountGeneration && SignedIn && accountSession.profile.canViewInstanceInventory,
                    sessionLifetime.Token);
                instanceCreationGeneration = (snapshot.canCreateIsolatedInstance || profile.canCreateIsolatedInstance) ? generation : -1;
                return snapshot;
            }
            catch
            {
                if (generation == accountGeneration) instanceCreationGeneration = -1;
                throw;
            }
        }

        private Task<object> InstanceCreationAsync(Dictionary<string, object> args)
        {
            RequireAccount();
            int generation = accountGeneration;
            return instanceCreation.SendAsync(accountSession.profile, args,
                () => generation == accountGeneration && SignedIn &&
                    (generation == instanceCreationGeneration || accountSession.profile.canCreateIsolatedInstance || accountSession.profile.canManageAccounts) &&
                    accountSession.profile.canViewInstanceInventory, sessionLifetime.Token);
        }

        private Task<object> AccountManagementAsync(string op, Dictionary<string, object> args)
        {
            RequireAccount();
            int generation = accountGeneration;
            TenantProfile profile = accountSession.profile;
            System.Func<bool> current = () => generation == accountGeneration && SignedIn;
            switch (op)
            {
                case "list": return accountManagement.ListAsync(profile, current, sessionLifetime.Token);
                case "create": return accountManagement.CreateAccountAsync(profile, args, current, sessionLifetime.Token);
                case "update": return accountManagement.UpdateAccountAsync(profile, args, current, sessionLifetime.Token);
                case "resetPassword": return accountManagement.ResetPasswordAsync(profile, args, current, sessionLifetime.Token);
                case "revokeSessions": return accountManagement.RevokeSessionsAsync(profile, args, current, sessionLifetime.Token);
                case "delete": return accountManagement.DeleteAccountAsync(profile, args, current, sessionLifetime.Token);
                case "createInvite": return accountManagement.CreateInviteAsync(profile, args, current, sessionLifetime.Token);
                case "revokeInvite": return accountManagement.RevokeInviteAsync(profile, args, current, sessionLifetime.Token);
                case "changePassword": return accountManagement.ChangeOwnPasswordAsync(profile, args, current, sessionLifetime.Token);
                default: throw new SafeFailure("不支持的账号管理操作。");
            }
        }

        private async Task<object> AccountProfileAsync()
        {
            RequireAccount();
            return await accountProfile.GetAsync(config, sessionLifetime.Token);
        }

        private async Task<object> SaveAccountProfileAsync(Dictionary<string, object> args)
        {
            RequireAccount();
            bool setAvatar = Bool(args, "setAvatar");
            string avatar = setAvatar && Value(args, "avatarDataUrl") != null ? Str(args, "avatarDataUrl", 100000) : null;
            return await accountProfile.UpdateAsync(config, Bool(args, "setName"), Str(args, "displayName", 400), setAvatar, avatar, sessionLifetime.Token);
        }

        private async Task<object> ServerStatusAsync(string history, double since)
        {
            if (!SignedIn) return new { state = "signedOut", error = "" };
            LauncherConfig current = config;
            if (current == null || !current.Ready) return new { state = "unsupported", error = "" };
            return await serverStatus.FetchAsync(current, history, since > 0 && since < 1e14 ? (long)since : 0, sessionLifetime.Token);
        }
    }
}
