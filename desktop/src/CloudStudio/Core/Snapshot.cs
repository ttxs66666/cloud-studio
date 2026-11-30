using System;
using System.Drawing;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace OrcaWorkbench
{
    internal sealed class SnapshotMeta
    {
        public string skin { get; set; }      // effective launcher theme at capture time
        public string bg { get; set; }        // page background, CSS rgb()
        public int textLen { get; set; }      // amount of text on the page when captured
        public int width { get; set; }        // image size in device pixels
        public int height { get; set; }
        public double dpr { get; set; }
        public long savedAt { get; set; }
    }

    // The last look of the workbench, shown instantly while the live page loads.
    // The image holds workbench content, so it is encrypted for this Windows user.
    internal static class SnapshotStore
    {
        private static readonly byte[] Entropy = Encoding.UTF8.GetBytes("OrcaWorkbench.snapshot.v1");
        private const int MaxBytes = 8 * 1024 * 1024;

        public static string ImagePath(string dir) { return Path.Combine(dir, "workbench-snapshot.bin"); }
        public static string MetaPath(string dir) { return Path.Combine(dir, "workbench-snapshot.json"); }

        public static void Save(string dir, byte[] jpeg, SnapshotMeta meta)
        {
            if (jpeg == null || jpeg.Length < 1024 || jpeg.Length > MaxBytes) return;
            Directory.CreateDirectory(dir);
            byte[] sealedBytes = ProtectedData.Protect(jpeg, Entropy, DataProtectionScope.CurrentUser);
            Atomic(ImagePath(dir), sealedBytes);
            Atomic(MetaPath(dir), new UTF8Encoding(false).GetBytes(Json.Write(meta)));
        }

        public static SnapshotMeta LoadMeta(string dir)
        {
            try
            {
                FileInfo file = new FileInfo(MetaPath(dir));
                if (!file.Exists || file.Length > 16 * 1024) return null;
                SnapshotMeta meta = Json.Read<SnapshotMeta>(File.ReadAllText(file.FullName, Encoding.UTF8));
                if (meta == null || meta.width <= 0 || meta.height <= 0 || meta.width > 16384 || meta.height > 16384) return null;
                if (meta.dpr < 0.5 || meta.dpr > 8) meta.dpr = 1;
                if (ParseColor(meta.bg) == null) meta.bg = "";
                return meta;
            }
            catch { return null; }
        }

        public static byte[] LoadImage(string dir)
        {
            try
            {
                FileInfo file = new FileInfo(ImagePath(dir));
                if (!file.Exists || file.Length > MaxBytes + 4096) return null;
                byte[] jpeg = ProtectedData.Unprotect(File.ReadAllBytes(file.FullName), Entropy, DataProtectionScope.CurrentUser);
                return jpeg.Length > 3 && jpeg[0] == 0xFF && jpeg[1] == 0xD8 ? jpeg : null;
            }
            catch { return null; }
        }

        public static void Clear(string dir)
        {
            try { File.Delete(ImagePath(dir)); } catch { }
            try { File.Delete(MetaPath(dir)); } catch { }
        }

        // "rgb(30, 31, 34)" / "rgba(30, 31, 34, 1)" -> opaque colour; anything else -> null.
        public static Color? ParseColor(string css)
        {
            if (String.IsNullOrEmpty(css) || css.Length > 64) return null;
            Match m = Regex.Match(css, @"\Argba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*([0-9.]+)\s*)?\)\z");
            if (!m.Success) return null;
            int r = int.Parse(m.Groups[1].Value), g = int.Parse(m.Groups[2].Value), b = int.Parse(m.Groups[3].Value);
            if (r > 255 || g > 255 || b > 255) return null;
            double alpha;
            if (m.Groups[4].Success && (!double.TryParse(m.Groups[4].Value, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out alpha) || alpha < 0.99)) return null;
            return Color.FromArgb(255, r, g, b);
        }

        private static void Atomic(string path, byte[] data)
        {
            string pending = path + ".pending";
            File.WriteAllBytes(pending, data);
            if (File.Exists(path)) File.Replace(pending, path, null); else File.Move(pending, path);
        }
    }
}
