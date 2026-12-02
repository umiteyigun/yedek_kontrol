(function () {
  "use strict";

  // Hub panel proxy: /o/{org}/n/{agent}  veya  /uyg/ac/{agent}/{repo}
  var PROXY_PREFIX_RE = /^(?:\/o\/[a-z0-9][a-z0-9_-]*\/n\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\/uyg\/ac\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/[a-z0-9][a-z0-9._-]*)$/i;

  function sanitizePrefix(value) {
    var text = String(value || "").trim().replace(/\/+$/, "");
    if (!text || !PROXY_PREFIX_RE.test(text)) {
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
