/* Behaviour shim injected into every dictionary entry page.
   It does NOT change the dictionary's own layout: it only adds
   sound playback, entry-link navigation, image fallback and
   reports in-page navigation to the app shell. */

(function () {
  'use strict';

  function play(url) {
    var path = url.replace(/^.*?\/res\/sound\//, '');
    if (path === url) {
      // not served through /res/sound/: fall back to the browser
      try {
        var a = new Audio(url);
        a.play().catch(function () {});
      } catch (e) {}
      return;
    }
    // play through Qt Multimedia (supports Speex and other codecs that
    // the browser cannot decode)
    fetch('/api/play?f=' + encodeURIComponent(path), { method: 'POST' })
      .catch(function () {});
  }

  function isSoundUrl(url) {
    return /\/res\/sound\//.test(url) ||
           /\.(mp3|wav|ogg|oga|m4a|aac|flac|spx)(\?|#|$)/i.test(url);
  }

  var RESOURCE_EXT_RE =
    /\.(css|js|mjs|png|jpe?g|gif|svg|webp|bmp|ico|mp3|wav|ogg|oga|m4a|aac|flac|spx|mp4|webm|woff2?|ttf|otf|eot|pdf|txt|json|html?|htm)$/i;

  var pendingAnchor = null;

  /* After an entry link with a #anchor is followed, scroll to the
     corresponding definition once the target entry has loaded. */
  function scrollToAnchor() {
    if (!pendingAnchor) return;
    var id = pendingAnchor;
    pendingAnchor = null;
    var el = document.getElementById(id) ||
             document.querySelector('a[name="' + id + '"]');
    if (el) {
      try {
        el.scrollIntoView({ block: 'start' });
      } catch (e) {
        el.scrollIntoView();
      }
    }
  }

  function openEntry(target) {
    target = (target || '').trim();
    if (!target) return;
    // entry links may carry a #anchor (e.g. entry://word#def1);
    // look up the word itself and scroll to the anchor afterwards
    var anchor = '';
    var h = target.indexOf('#');
    if (h !== -1) {
      anchor = target.slice(h + 1);
      target = target.slice(0, h).trim();
    }
    if (!target) return;
    pendingAnchor = anchor || null;
    location.href = '/entry/' + encodeURIComponent(target);
    try {
      if (window.parent && window.parent !== window &&
          typeof window.parent.onIframeNavigated === 'function') {
        window.parent.onIframeNavigated(target);
      }
    } catch (e) {}
  }

  window.addEventListener('load', scrollToAnchor);

  document.addEventListener('click', function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
    if (!el) return;
    var href = el.getAttribute('href') || '';
    if (href.charAt(0) === '#') return;

    if (isSoundUrl(href)) {
      ev.preventDefault();
      play(el.href || href);
      return;
    }

    // dictionary entry links: entry://word, mdict://word, mdx://word ...
    var m = href.match(/^(?:entry|mdict|mdx|dict):\/\/(.+)$/i);
    if (m) {
      ev.preventDefault();
      openEntry(decodeURIComponent(m[1]));
      return;
    }

    // plain relative links without a resource extension are entry links;
    // anything with a scheme (javascript:, data:, mailto: ...) or an
    // absolute path keeps its default behaviour
    if (href.charAt(0) !== '/' &&
        href.indexOf(':') === -1 &&
        !RESOURCE_EXT_RE.test(href.split('?')[0].split('#')[0])) {
      ev.preventDefault();
      openEntry(href.split('?')[0]);
    }
  }, true);

  document.addEventListener('error', function (ev) {
    var t = ev.target;
    if (t && t.tagName === 'IMG') {
      t.style.visibility = 'hidden';
    }
  }, true);

  /* forward ctrl + wheel zoom to the app shell (clamped there) */
  document.addEventListener('wheel', function (ev) {
    if (ev.ctrlKey || ev.metaKey) {
      ev.preventDefault();
      try {
        if (window.parent && window.parent !== window &&
            typeof window.parent.zoomBy === 'function') {
          window.parent.zoomBy(ev.deltaY < 0 ? 1 : -1);
        }
      } catch (e) {}
    }
  }, { passive: false });
})();
