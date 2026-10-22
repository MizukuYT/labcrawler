/* Тема оформления: светлая / тёмная / сакура. Выбор хранится в браузере; без выбора — как в системе. */
(function () {
  "use strict";
  var KEY = "lc-theme", THEMES = ["light", "dark", "sakura"], root = document.documentElement;

  function saved() {
    try { var v = localStorage.getItem(KEY); return THEMES.indexOf(v) >= 0 ? v : null; } catch (e) { return null; }
  }
  function apply(t) {
    if (t) root.setAttribute("data-theme", t); else root.removeAttribute("data-theme");
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = t === "dark" ? "dark" : (t ? "light" : "light dark");
  }
  apply(saved());

  document.addEventListener("DOMContentLoaded", function () {
    var box = document.getElementById("themes");
    if (!box) return;
    function mark() {
      var cur = saved() || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
      box.querySelectorAll("button[data-theme-set]").forEach(function (b) {
        b.setAttribute("aria-pressed", b.getAttribute("data-theme-set") === cur ? "true" : "false");
      });
    }
    box.addEventListener("click", function (e) {
      var b = e.target.closest("button[data-theme-set]");
      if (!b) return;
      var t = b.getAttribute("data-theme-set");
      try { localStorage.setItem(KEY, t); } catch (err) { /* без хранилища тема живёт до перезагрузки */ }
      apply(t); mark();
    });
    mark();
  });
})();
