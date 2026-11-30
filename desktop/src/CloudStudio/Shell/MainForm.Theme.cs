using System;
using System.Drawing;
using Microsoft.Win32;

namespace OrcaWorkbench
{
    // Skins. The page restyles itself; native code matches the window background (no
    // light flash while resizing or before the page paints) and the DWM frame colour.
    internal sealed partial class MainForm
    {
        private bool systemThemeHooked;

        // "system" follows Windows' app mode: dark → the warm dark skin.
        internal static string EffectiveTheme(string theme)
        {
            if (theme == "system") return Native.SystemPrefersDark() ? "dark" : "light";
            return theme == "dark" || theme == "deep" ? theme : "light";
        }

        internal static Color ThemeCanvas(string effective)
        {
            return ColorTranslator.FromHtml(effective == "dark" ? "#1F1E1D" : effective == "deep" ? "#0A1226" : "#ECF0F7");
        }

        private static Color ThemeBorder(string effective)
        {
            return ColorTranslator.FromHtml(effective == "dark" ? "#3A3935" : effective == "deep" ? "#22325A" : "#D8E2F0");
        }

        private void ApplyTheme()
        {
            string effective = EffectiveTheme(state.settings.theme);
            Color canvas = ThemeCanvas(effective);
            BackColor = canvas;
            if (shell != null) shell.DefaultBackgroundColor = canvas;
            if (workbench != null) workbench.DefaultBackgroundColor = canvas;
            secondary?.ApplyTheme(canvas);
            if (workbench != null && workbench.CoreWebView2 != null)
            {
                System.Threading.Tasks.Task refresh = UpdateWorkbenchThemeAsync(true);
            }
            if (IsHandleCreated) Native.ApplyWindowLook(Handle, effective != "light", ThemeBorder(effective));
            bool follow = state.settings.theme == "system";
            if (follow && !systemThemeHooked) { SystemEvents.UserPreferenceChanged += OnSystemPreference; systemThemeHooked = true; }
            else if (!follow && systemThemeHooked) UnhookSystemTheme();
        }

        private void OnSystemPreference(object sender, UserPreferenceChangedEventArgs e)
        {
            if (IsDisposed || (e.Category != UserPreferenceCategory.General && e.Category != UserPreferenceCategory.VisualStyle)) return;
            try { BeginInvoke(new Action(ApplyTheme)); } catch (InvalidOperationException) { }
        }

        private void UnhookSystemTheme()
        {
            if (!systemThemeHooked) return;
            SystemEvents.UserPreferenceChanged -= OnSystemPreference;
            systemThemeHooked = false;
        }

        internal static bool ThemeSnapshotCompatible(SnapshotMeta meta, string effective)
        {
            if (meta == null || meta.skin != effective) return false;
            Color? bg = SnapshotStore.ParseColor(meta.bg);
            return bg.HasValue && IsDark(bg.Value) == (effective != "light");
        }
    }
}
