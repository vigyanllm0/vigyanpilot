/**
 * vl-includes.js — Shared header/footer loader
 * As of the Tier-2 static bake (bake_partials.py), pages carry the header/
 * footer markup inline between <!--vl-*-bake-start/end--> markers — no
 * client-side fetch at all (that fetch chain wasted a round trip on every
 * page view and hid nav links from crawlers until JS ran).
 *
 * loadPartial() below now only fetches /partials/header and /partials/footer
 * when its placeholder is EMPTY — a safety net for any page not yet baked,
 * or a dev server serving unbaked markup. Production should show zero
 * /partials/* requests in the network panel.
 *
 * Fires 'vl-includes-loaded' on document after both partials resolve
 * (baked or fetched) so page scripts can safely access #hamburger,
 * #mobile-menu, etc.
 */
(function(){
  var pending = 2;
  function onLoad() {
    pending--;
    if (pending <= 0) {
      document.dispatchEvent(new Event('vl-includes-loaded'));
    }
  }

  function loadPartial(id, url) {
    var el = document.getElementById(id);
    if (!el) { onLoad(); return; }
    // Already baked into the page markup → nothing to fetch.
    if (el.hasChildNodes()) { onLoad(); return; }
    fetch(url, { credentials: 'same-origin' })
      .then(function(r) {
        if (r.ok) return r.text();
        // Clean URL unavailable → try the .html path once (dev servers
        // without clean-URL routing; production serves clean URLs 200).
        if (url.indexOf('.html') === -1) {
          return fetch(url + '.html', { credentials: 'same-origin' })
            .then(function(r2) { return r2.ok ? r2.text() : ''; });
        }
        return '';
      })
      .then(function(html) {
        if (html) {
          el.innerHTML = html;
        }
        onLoad();
      })
      .catch(function() { onLoad(); });
  }

  function initA11y() {
    // Dropdown ARIA toggle
    document.querySelectorAll('.drop-trigger').forEach(function(trigger) {
      var wrap = trigger.closest('.drop-wrap');
      if (!wrap) return;
      // Products/Services use .drop-panel; the plain menus use .drop-menu.
      var menu = wrap.querySelector('.drop-menu, .drop-panel');
      if (!menu) return;
      var set = function(open) {
        trigger.setAttribute('aria-expanded', String(!!open));
      };
      wrap.addEventListener('mouseenter', function() {
        delete wrap.dataset.menuClosed;
        set(true);
      });
      wrap.addEventListener('mouseleave', function() {
        if (!wrap.contains(document.activeElement)) set(false);
      });
      wrap.addEventListener('focusin', function() {
        if (!wrap.dataset.menuClosed) set(true);
      });
      wrap.addEventListener('focusout', function(e) {
        if (wrap.contains(e.relatedTarget)) return;
        set(false);
        // Clear the Escape latch once focus has left, so coming back to the
        // trigger later opens the panel again.
        delete wrap.dataset.menuClosed;
      });
      wrap.addEventListener('keydown', function(e) {
        if (e.key !== 'Escape') return;
        // Leave the nearest flyout first: Escape inside a domain closes that
        // domain and keeps you on its row, rather than dumping you back at the
        // trigger and losing your place.
        var openItem = wrap.querySelector('.dm-item.is-open');
        if (openItem) {
          openItem.classList.remove('is-open');
          var openRow = openItem.querySelector('.dm-row');
          if (openRow) {
            openRow.setAttribute('aria-expanded', 'false');
            openRow.focus();
            return;
          }
        }
        // Collapse without reopening on the trigger's own focus.
        wrap.dataset.menuClosed = '1';
        set(false);
        trigger.focus();
      });
      trigger.addEventListener('keydown', function(e) {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          delete wrap.dataset.menuClosed;
          set(true);
        }
      });

      // L2 flyouts: ArrowRight (or Space) on a domain row opens its tool list
      // and moves focus into it. Nothing opens on focus alone — see the note in
      // design-tokens.css for why.
      wrap.querySelectorAll('.dm-item').forEach(function(item) {
        var row = item.querySelector('.dm-row');
        var tools = item.querySelector('.dm-tools');
        if (!row || !tools) return;
        row.setAttribute('aria-haspopup', 'true');
        row.setAttribute('aria-expanded', 'false');
        var setItem = function(open) {
          item.classList.toggle('is-open', !!open);
          row.setAttribute('aria-expanded', String(!!open));
        };
        row.addEventListener('keydown', function(e) {
          if (e.key !== 'ArrowRight' && e.key !== ' ') return;
          e.preventDefault();
          delete wrap.dataset.menuClosed;
          set(true);
          setItem(true);
          var first = tools.querySelector('a');
          if (first) first.focus();
        });
        item.addEventListener('mouseleave', function() { setItem(false); });
        item.addEventListener('focusout', function(e) {
          if (!item.contains(e.relatedTarget)) setItem(false);
        });
      });
    });

    // Hamburger: ARIA, plus the toggle itself on the 254 pages that ship the
    // button without a handler of their own (blast, msa, most tool pages).
    // Snapshot the state at capture phase, before any page handler runs, then
    // adopt whatever it did; only toggle when nothing changed.
    var hamburger = document.getElementById('hamburger');
    var mobileMenu = document.getElementById('mobile-menu');
    if (hamburger && mobileMenu) {
      var stateBeforeClick = null;
      var drawerOpen = function() {
        return mobileMenu.classList.contains('open') ||
          getComputedStyle(mobileMenu).display !== 'none';
      };
      document.addEventListener('click', function(e) {
        if (e.target && e.target.closest && e.target.closest('#hamburger')) {
          stateBeforeClick = drawerOpen();
        }
      }, true);
      hamburger.addEventListener('click', function() {
        setTimeout(function() {
          var isOpen = drawerOpen();
          if (stateBeforeClick !== null && isOpen === stateBeforeClick) {
            mobileMenu.classList.toggle('open');
            hamburger.classList.toggle('active');
            isOpen = !stateBeforeClick;
          }
          stateBeforeClick = null;
          hamburger.setAttribute('aria-expanded', String(isOpen));
        }, 0);
      });
      document.addEventListener('keydown', function(e) {
        if (e.key !== 'Escape' || !mobileMenu.classList.contains('open')) return;
        mobileMenu.classList.remove('open');
        hamburger.classList.remove('active');
        hamburger.setAttribute('aria-expanded', 'false');
        hamburger.focus();
      });
    }

    // Nav avatar ARIA
    var avatar = document.getElementById('navAvatar');
    if (avatar) {
      avatar.addEventListener('keydown', function(e) {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          avatar.click();
        }
      });
    }

    // Logout div ARIA
    document.querySelectorAll('.ud-item.logout').forEach(function(el) {
      el.addEventListener('keydown', function(e) {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          el.click();
        }
      });
    });

    // The header partial's mobile-menu "Search" CTA calls closeMobileMenu();
    // not every page defines it (inline hamburger scripts vary per page).
    // Provide a global fallback so that click never throws.
    if (typeof window.closeMobileMenu !== 'function') {
      window.closeMobileMenu = function() {
        var m = document.getElementById('mobile-menu');
        var h = document.getElementById('hamburger');
        if (m) m.classList.remove('open');
        if (h) { h.classList.remove('active'); h.setAttribute('aria-expanded', 'false'); }
      };
    }
  }

  // Load header and footer when DOM is ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function() {
      loadPartial('vl-header', '/partials/header');
      loadPartial('vl-footer', '/partials/footer');
    });
  } else {
    loadPartial('vl-header', '/partials/header');
    loadPartial('vl-footer', '/partials/footer');
  }

  document.addEventListener('vl-includes-loaded', initA11y);
})();
