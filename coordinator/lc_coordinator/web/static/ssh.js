(function () {
  var form = document.querySelector("form.termwin");
  if (!form) return;

  var cmdInput = document.getElementById("cmd");
  var stateInput = form.querySelector('input[name="state"]');
  var csrfInput = form.querySelector('input[name="_csrf"]');
  var screen = form.querySelector(".termscreen");
  var termbox = form.querySelector(".termbox");
  var inputRow = form.querySelector(".t-input");
  var titleEl = form.querySelector(".term-title .ttl");
  var promptDirEl = form.querySelector(".t-input .p-dir");
  var datalistEl = document.getElementById("ssh-used");
  var errBox = document.getElementById("ssh-err");

  if (!cmdInput || !stateInput || !csrfInput || !screen || !inputRow) return;

  var histList = Array.from(datalistEl ? datalistEl.options : []).map(function (o) { return o.value; });
  var histIdx = histList.length;
  var draft = "";
  var busy = false;

  function setBusy(flag) {
    busy = flag;
    cmdInput.readOnly = flag;
    var btns = form.querySelectorAll('.term-tools button');
    btns.forEach(function (b) { b.disabled = flag; });
  }

  function showError(msg) {
    if (!errBox) return;
    if (msg) {
      errBox.textContent = msg;
      errBox.hidden = false;
    } else {
      errBox.textContent = "";
      errBox.hidden = true;
    }
  }

  function buildEntry(item, ident) {
    var entry = document.createElement("span");
    entry.className = "t-entry";

    var p = document.createElement("span");
    p.className = "p-uh";
    p.textContent = ident;
    var c1 = document.createElement("span");
    c1.className = "p-c";
    c1.textContent = ":";
    var d = document.createElement("span");
    d.className = "p-dir";
    d.textContent = item.cwd_tilde || "/";
    var c2 = document.createElement("span");
    c2.className = "p-c";
    c2.textContent = "$";

    entry.appendChild(p);
    entry.appendChild(c1);
    entry.appendChild(d);
    entry.appendChild(c2);
    entry.appendChild(document.createTextNode(" " + (item.cmd || "") + "\n"));

    if (item.out) {
      var out = document.createElement("span");
      out.className = item.bad ? "t-err" : "t-out";
      out.textContent = item.out + "\n";
      entry.appendChild(out);
    }
    return entry;
  }

  function renderResult(data) {
    if (data.redirect) {
      window.location.assign(data.redirect);
      return;
    }
    showError(data.error || "");
    if (!data.connected) {
      cmdInput.disabled = true;
      stateInput.value = "";
      return;
    }
    stateInput.value = data.state || "";
    if (titleEl && data.ttl) titleEl.textContent = data.ttl;
    if (promptDirEl && data.cwd_tilde) promptDirEl.textContent = data.cwd_tilde;

    var old = screen.querySelectorAll(".t-entry");
    old.forEach(function (el) { el.remove(); });
    (data.hist || []).forEach(function (item) {
      screen.insertBefore(buildEntry(item, data.ident || ""), inputRow);
    });

    if (datalistEl && Array.isArray(data.used)) {
      datalistEl.textContent = "";
      data.used.forEach(function (u) {
        var opt = document.createElement("option");
        opt.value = u;
        datalistEl.appendChild(opt);
      });
      histList = data.used.slice();
      histIdx = histList.length;
      draft = "";
    }

    cmdInput.value = "";
    if (termbox) termbox.scrollTop = 0;
  }

  cmdInput.addEventListener("keydown", function (e) {
    if (e.key === "ArrowUp" && histList.length > 0) {
      e.preventDefault();
      if (histIdx === histList.length) draft = cmdInput.value;
      if (histIdx > 0) histIdx -= 1;
      cmdInput.value = histList[histIdx] || "";
    } else if (e.key === "ArrowDown" && histList.length > 0) {
      e.preventDefault();
      if (histIdx < histList.length) histIdx += 1;
      cmdInput.value = histIdx >= histList.length ? draft : (histList[histIdx] || "");
    }
  });

  form.addEventListener("submit", async function (e) {
    var sub = e.submitter || null;
    if (sub && sub.hasAttribute("formaction")) {
      return;
    }
    e.preventDefault();
    if (busy) return;

    var quick = sub && sub.name === "quick" ? (sub.value || "") : "";
    var action = form.getAttribute("action");
    if (!action) return;

    setBusy(true);
    try {
      var resp = await fetch(action, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfInput.value,
          "X-Requested-With": "fetch"
        },
        body: JSON.stringify({
          command: quick ? "" : cmdInput.value,
          quick: quick,
          state: stateInput.value
        })
      });
      if (resp.status === 401 || resp.status === 403) {
        window.location.reload();
        return;
      }
      var data = await resp.json();
      renderResult(data);
    } catch (_err) {
      showError("Ошибка сети при отправке команды. Повторите попытку.");
    } finally {
      setBusy(false);
      if (!cmdInput.disabled) cmdInput.focus();
    }
  });
})();
