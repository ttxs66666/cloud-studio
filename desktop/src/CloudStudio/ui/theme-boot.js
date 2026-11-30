// Applies the last chosen skin before the first paint, so a dark skin never flashes
// white while the app starts. The app confirms it from native settings afterwards.
(function () {
  var skin = 'light';
  try {
    var preview = new URLSearchParams(location.search).get('theme');
    skin = preview || localStorage.getItem('orca.theme') || 'light';
  } catch (error) { /* storage unavailable: keep light */ }
  if (skin === 'system') skin = window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  if (skin !== 'dark' && skin !== 'deep') skin = 'light';
  document.documentElement.setAttribute('data-theme', skin);
})();
