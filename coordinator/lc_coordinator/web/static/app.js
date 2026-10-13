/* Минимальный клиентский код без внешних библиотек и без eval (совместим с CSP script-src 'self'). */
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  var csrf = meta ? meta.content : "";

  function flash(msg, ok) {
    var el = document.getElementById("flash");
    if (!el) return;
    el.textContent = msg;
    el.className = "flash " + (ok ? "ok" : "err");
    el.hidden = false;
    clearTimeout(el._t);
    el._t = setTimeout(function () { el.hidden = true; }, 9000);
  }

  function post(url, body) {
    return fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "X-CSRF-Token": csrf, "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      if (r.status === 401) { location.href = "/login"; return null; }
      return r.json().catch(function () { return {}; }).then(function (d) {
        return { ok: r.ok && d.ok !== false, data: d, status: r.status };
      });
    });
  }

  function handle(res) {
    if (!res) return;
    var d = res.data || {};
    var msg = d.message || d.detail || (res.ok ? "Готово" : "Ошибка " + res.status);
    if (typeof msg !== "string") msg = JSON.stringify(msg);
    flash(msg, res.ok);
    if (d.enrollment_tokens || d.enrollment_token) {
      var box = document.getElementById("tokens");
      if (box) {
        var t = d.enrollment_tokens || { token: d.enrollment_token };
        box.textContent = "Токены регистрации (показываются один раз):\n" +
          Object.keys(t).map(function (k) { return k + ": " + t[k]; }).join("\n");
        box.hidden = false;
      }
    }
    if (res.ok && d.redirect) { setTimeout(function () { location.href = d.redirect; }, d.enrollment_tokens ? 6000 : 300); }
    else if (res.ok && d.reload) { setTimeout(function () { location.reload(); }, 400); }
  }

  /* Периодическое обновление фрагментов (оперативные метрики не реже раза в 5 с). */
  document.querySelectorAll("[data-refresh]").forEach(function (el) {
    var url = el.getAttribute("data-refresh");
    var interval = parseInt(el.getAttribute("data-interval") || "3000", 10);
    var busy = false;
    function tick(force) {
      if ((document.hidden && force !== true) || busy) return;
      busy = true;
      fetch(url, { credentials: "same-origin" }).then(function (r) {
        if (r.status === 401 || (r.redirected && r.url.indexOf("/login") >= 0)) { location.href = "/login"; return null; }
        return r.ok ? r.text() : null;
      }).then(function (html) {
        if (html === null) return;
        // DOMParser не исполняет скрипты; разметка уже экранирована на сервере (Jinja autoescape)
        var doc = new DOMParser().parseFromString(html, "text/html");
        // раскрытые блоки «Все показатели» не должны схлопываться при каждом обновлении
        var open = {};
        el.querySelectorAll("details[data-k]").forEach(function (d) { open[d.getAttribute("data-k")] = d.open; });
        el.replaceChildren.apply(el, Array.prototype.slice.call(doc.body.childNodes));
        el.querySelectorAll("details[data-k]").forEach(function (d) {
          var k = d.getAttribute("data-k");
          if (k in open) d.open = open[k];
        });
      })
        .catch(function () {}).then(function () { busy = false; });
    }
    tick(true);                       // первая загрузка — всегда, даже если вкладка ещё считается скрытой
    setInterval(tick, interval);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(true); });
  });

  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-post]");
    if (!b || b.tagName === "FORM") return;
    e.preventDefault();
    if (b.dataset.confirm && !window.confirm(b.dataset.confirm)) return;
    var body = {};
    if (b.dataset.body) { try { body = JSON.parse(b.dataset.body); } catch (err) { body = {}; } }
    var label = b.textContent;
    b.disabled = true;
    if (b.dataset.busy) b.textContent = b.dataset.busy;
    post(b.dataset.post, body).then(handle).then(function () { b.disabled = false; b.textContent = label; });
  });

  function setPath(obj, path, value) {
    var parts = path.split("::");   // "::" — чтобы имена серверов с точками не ломали вложенность
    var cur = obj;
    for (var i = 0; i < parts.length - 1; i++) { cur = cur[parts[i]] = cur[parts[i]] || {}; }
    cur[parts[parts.length - 1]] = value;
  }

  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (!f.matches || !f.matches("form[data-post]")) return;
    e.preventDefault();
    var body = {};
    new FormData(f).forEach(function (v, k) {
      if (v === "") return;
      var input = f.elements[k];
      var isNum = input && input.type === "number";
      setPath(body, k, isNum ? Number(v) : v);
    });
    var btn = f.querySelector("button[type=submit]");
    var label = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; if (f.dataset.busy) btn.textContent = f.dataset.busy; }
    post(f.getAttribute("data-post"), body).then(handle).then(function () { if (btn) { btn.disabled = false; btn.textContent = label; } });
  });

  document.querySelectorAll("select[data-nav]").forEach(function (s) {
    s.addEventListener("change", function () { location.href = s.getAttribute("data-nav") + s.value; });
  });

  var lo = document.getElementById("logout");
  if (lo) lo.addEventListener("click", function () {
    post("/logout").then(function () { location.href = "/login"; });
  });
})();
