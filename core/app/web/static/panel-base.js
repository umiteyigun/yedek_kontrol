(function () {
  "use strict";

  // Sadece yedek-core panel proxy oneki.
  // Host-ajan terminali (/kurum/.../pty + kurum-terminal.js) burayi kullanmaz.
  var PROXY_PREFIX_RE = /^(?:\/o\/[a-z0-9][a-z0-9_-]*\/n\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\/uyg\/ac\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/[a-z0-9][a-z0-9._-]*)$/i;

  function sanitizePrefix(value) {
    var text = String(value || "").trim().replace(/\/+$/, "");
    // Host-ajan / kurum PTY sayfalari asla panel prefix sayilmasin
    if (!text || /^\/kurum\b/i.test(text) || /\/pty\b/i.test(text)) {
      return "";
    }
    if (!PROXY_PREFIX_RE.test(text)) {
      return "";
    }
    return text;
  }

  function readMetaPrefix() {
    var el = document.querySelector('meta[name="yedek-proxy-prefix"]');
    if (!el) return "";
    return sanitizePrefix(el.getAttribute("content") || "");
  }

  function prefixFromPath() {
    var path = window.location.pathname || "";
    // Host-ajan terminal URL: /kurum/{mid}/ajan/{id}/terminal — dokunma
    if (/^\/kurum\//i.test(path)) {
      return "";
    }
    var m = path.match(/^(\/o\/[^/]+\/n\/[^/]+)/i);
    if (!m) {
      m = path.match(/^(\/uyg\/ac\/[^/]+\/[^/]+)/i);
    }
    return m ? sanitizePrefix(m[1]) : "";
  }

  window.yedekAssetBase = function () {
    return readMetaPrefix() || prefixFromPath() || "";
  };
})();
