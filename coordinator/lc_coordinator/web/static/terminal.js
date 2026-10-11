/* Построчный SSH-терминал поверх защищённого WebSocket. Ключей и секретов в браузере нет. */
(function () {
  "use strict";
  var btn = document.getElementById("t-connect");
  if (!btn) return;
  var out = document.getElementById("t-out");
  var input = document.getElementById("t-in");
  var send = document.getElementById("t-send");
  var closeBtn = document.getElementById("t-close");
  var ctrlc = document.getElementById("t-ctrlc");
  var status = document.getElementById("t-status");
  var form = document.getElementById("t-form");
  var meta = document.querySelector('meta[name="csrf-token"]');
  var ws = null;

  function print(text) {
    out.appendChild(document.createTextNode(text));     // textContent-семантика: вывод сервера не интерпретируется как HTML
    if (out.childNodes.length > 2000) out.removeChild(out.firstChild);
    out.scrollTop = out.scrollHeight;
  }
  function setState(connected) {
    input.disabled = send.disabled = !connected;
    closeBtn.disabled = ctrlc.disabled = !connected;
    btn.disabled = connected;
    if (connected) input.focus();
  }

  btn.addEventListener("click", function () {
    var scheme = location.protocol === "https:" ? "wss://" : "ws://";
    ws = new WebSocket(scheme + location.host + btn.getAttribute("data-ws"));
    status.textContent = "подключение…";
    ws.onopen = function () { ws.send(JSON.stringify({ type: "auth", csrf: meta ? meta.content : "" })); };
    ws.onmessage = function (ev) {
      var m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === "ready") { status.textContent = "подключено к " + m.server + " (сессия " + m.session + ")"; setState(true); }
      else if (m.type === "output") print(m.data);
      else if (m.type === "denied") print("\n[команда заблокирована политикой: " + m.reason + "]\n");
      else if (m.type === "error") { status.textContent = "ошибка: " + m.message; print("\n[ошибка: " + m.message + "]\n"); }
      else if (m.type === "closed") { status.textContent = "сессия завершена (" + m.reason + ")"; }
    };
    ws.onclose = function () { setState(false); if (status.textContent.indexOf("ошибка") !== 0) status.textContent = "не подключено"; };
  });

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (!ws || ws.readyState !== 1) return;
    ws.send(JSON.stringify({ type: "input", data: input.value + "\r" }));
    input.value = "";
  });
  ctrlc.addEventListener("click", function () { if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: "input", data: "\x03" })); });
  closeBtn.addEventListener("click", function () { if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: "close" })); });
})();
