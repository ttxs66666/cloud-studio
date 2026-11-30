using System;
using System.Runtime.InteropServices;

namespace OrcaWorkbench
{
    internal static class Native
    {
        public const int WM_NCCALCSIZE = 0x0083, WM_NCHITTEST = 0x0084, WM_NCLBUTTONDOWN = 0x00A1, WM_DPICHANGED = 0x02E0;
        public const int HTCAPTION = 2, HTTOP = 12, HTTOPLEFT = 13, HTTOPRIGHT = 14;
        public const int GWL_STYLE = -16, GWL_EXSTYLE = -20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWA_BORDER_COLOR = 34, DWMWCP_ROUND = 2;
        public const uint SWP_NOZORDER = 0x0004, SWP_NOACTIVATE = 0x0010;

        [StructLayout(LayoutKind.Sequential)] public struct RECT { public int left, top, right, bottom; }
        [StructLayout(LayoutKind.Sequential)] public struct NCCALCSIZE_PARAMS { public RECT rgrc0, rgrc1, rgrc2; public IntPtr lppos; }

        [DllImport("user32.dll")] public static extern bool ReleaseCapture();
        [DllImport("user32.dll")] public static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);
        [DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr hWnd);
        [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);
        [DllImport("user32.dll", EntryPoint = "GetWindowLong")] private static extern int GetWindowLong32(IntPtr hWnd, int index);
        [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr hWnd);
        [DllImport("user32.dll")] private static extern bool AdjustWindowRectExForDpi(ref RECT rect, int style, bool menu, int exStyle, uint dpi);
        [DllImport("user32.dll")] private static extern bool AdjustWindowRectEx(ref RECT rect, int style, bool menu, int exStyle);
        [DllImport("dwmapi.dll")] private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attribute, ref int value, int size);
        [DllImport("shell32.dll", CharSet = CharSet.Unicode)] private static extern int SetCurrentProcessExplicitAppUserModelID(string appId);
        [DllImport("shell32.dll", CharSet = CharSet.Unicode)] private static extern int GetCurrentProcessExplicitAppUserModelID(out IntPtr appId);

        // Must run before the first window is created.
        public static bool SetAppUserModelId(string appId)
        {
            try { return SetCurrentProcessExplicitAppUserModelID(appId) == 0; }
            catch (EntryPointNotFoundException) { return false; }
        }

        public static string GetAppUserModelId()
        {
            IntPtr value = IntPtr.Zero;
            try
            {
                if (GetCurrentProcessExplicitAppUserModelID(out value) != 0 || value == IntPtr.Zero) return null;
                return Marshal.PtrToStringUni(value);
            }
            catch (EntryPointNotFoundException) { return null; }
            finally { if (value != IntPtr.Zero) Marshal.FreeCoTaskMem(value); }
        }

        public static uint DpiOf(IntPtr hwnd)
        {
            try { uint dpi = GetDpiForWindow(hwnd); return dpi == 0 ? 96u : dpi; }
            catch (EntryPointNotFoundException) { return 96u; }
        }

        // Thickness of the native sizing frame for this window's style and DPI.
        public static void FrameThickness(IntPtr hwnd, out int x, out int y)
        {
            int style = GetWindowLong32(hwnd, GWL_STYLE), exStyle = GetWindowLong32(hwnd, GWL_EXSTYLE);
            RECT rect = new RECT();
            bool ok;
            try { ok = AdjustWindowRectExForDpi(ref rect, style, false, exStyle, DpiOf(hwnd)); }
            catch (EntryPointNotFoundException) { ok = AdjustWindowRectEx(ref rect, style, false, exStyle); }
            if (!ok) { x = y = 8; return; }
            x = Math.Max(0, -rect.left);
            y = Math.Max(0, rect.bottom);
        }

        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;

        // Rounded corners, a border that matches the skin, and dark system chrome
        // (frame, scroll bars of native dialogs) for the dark skins.
        public static void ApplyWindowLook(IntPtr hwnd, bool dark, System.Drawing.Color border)
        {
            try
            {
                int round = DWMWCP_ROUND;
                DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ref round, sizeof(int));
                int colorRef = border.R | (border.G << 8) | (border.B << 16); // COLORREF is 0x00BBGGRR
                DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ref colorRef, sizeof(int));
                int useDark = dark ? 1 : 0;
                DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref useDark, sizeof(int));
            }
            catch { /* Windows 10: attributes are optional. */ }
        }

        // Windows "app mode" (Settings > Personalization > Colors); true when apps use dark.
        public static bool SystemPrefersDark()
        {
            try
            {
                object value = Microsoft.Win32.Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme", 1);
                return value is int && (int)value == 0;
            }
            catch { return false; }
        }
    }

    // Vista-style folder picker (IFileOpenDialog with FOS_PICKFOLDERS).
    internal static class FolderPicker
    {
        public static string Pick(IntPtr owner, string title, string initialPath)
        {
            IFileDialog dialog = (IFileDialog)new FileOpenDialogRcw();
            try
            {
                uint options;
                dialog.GetOptions(out options);
                dialog.SetOptions(options | 0x20 /*PICKFOLDERS*/ | 0x40 /*FORCEFILESYSTEM*/ | 0x800 /*PATHMUSTEXIST*/);
                dialog.SetTitle(title);
                if (!String.IsNullOrEmpty(initialPath) && System.IO.Directory.Exists(initialPath))
                {
                    try
                    {
                        Guid shellItem = typeof(IShellItem).GUID;
                        IShellItem folder;
                        SHCreateItemFromParsingName(initialPath, IntPtr.Zero, ref shellItem, out folder);
                        if (folder != null) dialog.SetFolder(folder);
                    }
                    catch { }
                }
                if (dialog.Show(owner) != 0) return null;
                IShellItem result;
                dialog.GetResult(out result);
                IntPtr name;
                result.GetDisplayName(0x80058000 /*SIGDN_FILESYSPATH*/, out name);
                try { return Marshal.PtrToStringUni(name); }
                finally { Marshal.FreeCoTaskMem(name); }
            }
            finally { Marshal.ReleaseComObject(dialog); }
        }

        [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")] private class FileOpenDialogRcw { }

        [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IFileDialog
        {
            [PreserveSig] int Show(IntPtr parent);
            void SetFileTypes(uint count, IntPtr filterSpec);
            void SetFileTypeIndex(uint index);
            void GetFileTypeIndex(out uint index);
            void Advise(IntPtr events, out uint cookie);
            void Unadvise(uint cookie);
            void SetOptions(uint options);
            void GetOptions(out uint options);
            void SetDefaultFolder(IShellItem item);
            void SetFolder(IShellItem item);
            void GetFolder(out IShellItem item);
            void GetCurrentSelection(out IShellItem item);
            void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string name);
            void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string name);
            void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
            void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string text);
            void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
            void GetResult(out IShellItem item);
            void AddPlace(IShellItem item, int place);
            void SetDefaultExtension([MarshalAs(UnmanagedType.LPWStr)] string extension);
            void Close(int hr);
            void SetClientGuid(ref Guid guid);
            void ClearClientData();
            void SetFilter(IntPtr filter);
        }

        [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IShellItem
        {
            void BindToHandler(IntPtr bindContext, ref Guid handler, ref Guid riid, out IntPtr result);
            void GetParent(out IShellItem parent);
            void GetDisplayName(uint form, out IntPtr name);
            void GetAttributes(uint mask, out uint attributes);
            void Compare(IShellItem other, uint hint, out int order);
        }

        [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
        private static extern void SHCreateItemFromParsingName(string path, IntPtr bindContext, ref Guid riid, out IShellItem item);
    }
}
