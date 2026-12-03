// Applies the saved (or system) colour theme before first paint so dark mode never flashes.
// Loaded as a same-origin script from index.html so it complies with CSP `script-src 'self'`.
(function () {
  try {
    var stored = localStorage.getItem('ci-theme');
    var prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    var resolved = stored === 'light' || stored === 'dark' ? stored : (prefersDark ? 'dark' : 'light');
    if (resolved === 'dark') {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
  } catch (e) {
    document.documentElement.classList.add('dark');
  }
})();
