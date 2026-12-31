/* Deterrence for the public site: blocks the usual shortcuts that open
   DevTools / view-source. It cannot stop a determined user (browser menu,
   extensions, disabled JS) - it only removes the easy paths.
   Staff pages (/admin*, /cms*) are exempt so debugging stays possible. */
(function () {
  var path = location.pathname || '/';
  if (/^\/(admin|cms)/.test(path)) return;

  document.addEventListener('contextmenu', function (e) {
    e.preventDefault();
  });

  document.addEventListener('keydown', function (e) {
    var k = (e.key || '').toLowerCase();
    var mod = e.ctrlKey || e.metaKey;
    var blocked =
      e.key === 'F12' ||
      (mod && e.shiftKey && (k === 'i' || k === 'j' || k === 'c')) ||
      (e.metaKey && e.altKey && (k === 'i' || k === 'j' || k === 'c')) ||
      (mod && !e.shiftKey && !e.altKey && k === 'u');
    if (blocked) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);
})();
