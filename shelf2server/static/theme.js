// Applied before the page paints so there is no flash of the wrong theme.
(function () {
  try {
    var t = localStorage.getItem('theme');
    document.documentElement.setAttribute('data-theme', t === 'light' || t === 'system' ? t : 'dark');
  } catch (e) { document.documentElement.setAttribute('data-theme', 'dark'); }
})();
