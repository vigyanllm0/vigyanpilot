/* Click-to-play YouTube facade: swaps the lightweight poster button for a
   privacy-friendly (youtube-nocookie.com) iframe only after a user click. */
(function () {
  'use strict';
  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('.yt-lite') : null;
    if (!btn || btn.dataset.loaded) return;
    var id = btn.getAttribute('data-yt');
    if (!id || !/^[A-Za-z0-9_-]{6,20}$/.test(id)) return;
    var frame = document.createElement('iframe');
    frame.src = 'https://www.youtube-nocookie.com/embed/' + id + '?autoplay=1&rel=0';
    frame.title = btn.getAttribute('data-title') || 'YouTube video player';
    frame.allow = 'accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share';
    frame.allowFullscreen = true;
    frame.style.cssText = 'position:absolute;top:0;left:0;width:100%;height:100%;border:none';
    btn.dataset.loaded = '1';
    btn.replaceWith(frame);
  });
})();
