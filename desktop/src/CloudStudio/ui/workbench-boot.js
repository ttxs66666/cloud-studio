// Registered before navigation by the native host. No storage or editor preferences
// are changed. Official WebConnect control IDs verified against orca.elice.pro.
(function (skin) {
  'use strict';
  if (window.top !== window) return;
  if (!document.documentElement) {
    const waiting = new MutationObserver(() => {
      if (!document.documentElement) return;
      waiting.disconnect();
      install();
    });
    waiting.observe(document, { childList: true, subtree: true });
  } else install();
  function install() {
    const html = document.documentElement;
    const previousStyle = document.getElementById('orca-launch-surface');
    if (previousStyle) previousStyle.remove();
    if (window.__orcaLaunchSurfaceObserver) window.__orcaLaunchSurfaceObserver.disconnect();
    const palette = skin === 'deep'
      ? ['#0A1226', '#0F1A33', '#E6ECFB', '#A3B0CE', '#1C2A4C', '#6E9EFF']
      : skin === 'dark'
        ? ['#1F1E1D', '#262624', '#EEECE5', '#BDBAB0', '#3A3935', '#D97757']
        : ['#ECF0F7', '#FFFFFF', '#121A2B', '#535E76', '#D8E2F0', '#2456E6'];
    const [canvas, card, ink, muted, border, accent] = palette;
    html.setAttribute('data-orca-launch-theme', skin);
    html.setAttribute('data-orca-launch-boot', '');
    const style = document.createElement('style');
    style.id = 'orca-launch-surface';
    // Boot colours apply only to the empty document. Pairing variables are scoped by
    // both official input IDs, so the editor's own theme wins as soon as it appears.
    const pair = 'html[data-orca-launch-theme]:has(#web-runtime-name):has(#web-runtime-pairing-code)';
    style.textContent = `
html[data-orca-launch-boot], html[data-orca-launch-boot] body, html[data-orca-launch-boot] #root { background:${canvas} !important; }
${pair} { color-scheme:${skin === 'light' ? 'light' : 'dark'}; }
${pair}, ${pair} #root { --background:${canvas}; --foreground:${ink}; --card:${card}; --card-foreground:${ink}; --popover:${card}; --popover-foreground:${ink}; --muted:${card}; --muted-foreground:${muted}; --secondary:${card}; --secondary-foreground:${ink}; --accent:${card}; --accent-foreground:${ink}; --border:${border}; --input:${border}; --ring:${accent}; --primary:${accent}; --primary-foreground:#FFFFFF; }
${pair}, ${pair} body { background:${canvas} !important; color:${ink}; }
`;
    html.appendChild(style);
    function check() {
      const body = document.body;
      if (!body) return;
      const root = document.getElementById('root');
      // Mutation callbacks run before paint; release the temporary canvas before
      // real content paints. The pairing-only CSS remains until that form leaves.
      if (root ? root.children.length : (document.readyState !== 'loading' && (body.innerText || '').trim())) {
        html.removeAttribute('data-orca-launch-boot');
        observer.disconnect();
        if (window.__orcaLaunchSurfaceObserver === observer) delete window.__orcaLaunchSurfaceObserver;
      }
    }
    const observer = new MutationObserver(check);
    window.__orcaLaunchSurfaceObserver = observer;
    observer.observe(html, { childList: true, subtree: true, characterData: true });
    document.addEventListener('DOMContentLoaded', check, { once: true });
    check();
  }
})(__ORCA_LAUNCH_THEME__);
