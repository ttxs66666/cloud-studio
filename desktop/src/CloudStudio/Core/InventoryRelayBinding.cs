using System;
using System.IO;
using System.Net.Http;
using System.Security;
using System.Security.Cryptography;
using System.Text;

namespace OrcaWorkbench
{
    internal static class InventoryRelayBinding
    {
        internal const string OrcaHeader = "X-Orca-Inventory-Orca-Installation-Sha256";
        internal const string T3Header = "X-Orca-Inventory-T3-Installation-Sha256";
        private const int MaxSettingsSize = 64 * 1024;

        public static void AddHeaders(HttpRequestMessage request, string backendRoot)
        {
            string drive = Path.GetPathRoot(backendRoot);
            if (String.IsNullOrEmpty(drive) || drive.StartsWith(@"\\", StringComparison.Ordinal)) return;

            // These are the two existing backend metadata paths. Credentials are stored elsewhere.
            string orca = InstallationHash(Path.Combine(backendRoot, "settings.json"));
            string t3 = InstallationHash(Path.Combine(backendRoot, "channels", "t3", "settings.json"));
            if (orca != null && orca == t3) return;
            if (orca != null) request.Headers.Add(OrcaHeader, orca);
            if (t3 != null) request.Headers.Add(T3Header, t3);
        }

        private static string InstallationHash(string path)
        {
            try
            {
                if ((File.GetAttributes(path) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                    return null;
                using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                using (var reader = new StreamReader(stream, new UTF8Encoding(false, true)))
                {
                    long length = stream.Length;
                    if (length > MaxSettingsSize) return null;
                    char[] buffer = new char[(int)length + 1];
                    int count = reader.ReadBlock(buffer, 0, buffer.Length);
                    if (count > length) return null;
                    Settings settings = Json.Read<Settings>(new string(buffer, 0, count));
                    Guid id;
                    if (settings == null || !(Guid.TryParseExact(settings.installation_id, "N", out id)
                        || Guid.TryParseExact(settings.installation_id, "D", out id)) || id == Guid.Empty) return null;
                    using (SHA256 sha = SHA256.Create())
                    {
                        byte[] digest = sha.ComputeHash(Encoding.UTF8.GetBytes(id.ToString("D")));
                        return BitConverter.ToString(digest).Replace("-", "").ToLowerInvariant();
                    }
                }
            }
            catch (Exception error) when (error is IOException || error is UnauthorizedAccessException ||
                error is ArgumentException || error is InvalidOperationException || error is SecurityException)
            {
                return null; // Optional observations never prevent a normal session refresh.
            }
        }

        private sealed class Settings
        {
            public string installation_id { get; set; }
        }
    }
}
