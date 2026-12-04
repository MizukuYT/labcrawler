"""Сайт без JavaScript: формы, мост «форма → JSON-обработчик → перенаправление», подтверждения, токены, консоль SSH."""
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.web import formbridge as fb
from lc_coordinator.web import sshconsole as sshc
from tests.conftest import JOB_YAML
from tests.integration.test_web import csrf_of, login_form, seed_dashboard


def form(client, url, data, referer="https://testserver/jobs"):
    return client.post(url, data={"_csrf": csrf_of(client), **data}, headers={"Referer": referer})


def test_form_to_json_nesting_and_empty_fields():
    body = b"_csrf=T&name=%D0%B0&srv%3A%3Aw1=on&thr%3A%3Aw1=3&rate=&url=http%3A%2F%2Fx%2F%7Bid%7D"
    data, csrf, back = fb.form_to_json(body + b"&_back=%2Fjobs%2F3")
    assert back == "/jobs/3" and csrf == "T" and data == {"name": "а", "srv": {"w1": "on"}, "thr": {"w1": "3"}, "url": "http://x/{id}"}


@pytest.mark.parametrize("ref,host,expected", [
    (None, "h", "/"), ("https://h/jobs/3?x=1&flash=a&fok=1", "h", "/jobs/3?x=1"), ("https://evil.example/steal", "h", "/"),
    ("//evil.example/x", "h", "/"), ("https://h", "h", "/")])
def test_safe_back_never_leaves_the_site(ref, host, expected):
    assert fb.safe_back(ref, host) == expected


def test_html_form_creates_a_job_and_redirects_with_a_message(lc_app):
    co, _ = login_form(lc_app, "operator")
    r = form(co, "/ui/jobs/create", {"name": "из формы", "config_yaml": JOB_YAML})
    assert r.status_code == 200 and "Токен регистрации" in r.text and "w1:" in r.text and "<script" not in r.text   # токены — не в адресе
    assert "no-store" in r.headers["cache-control"]
    bad = form(co, "/ui/jobs/create", {"config_yaml": "job: ["})
    assert bad.status_code == 303 and bad.headers["location"].startswith("/jobs?flash=") and "fok=0" in bad.headers["location"]
    page = co.get(bad.headers["location"]).text
    assert 'class="flash err"' in page and "<script" not in page


def test_form_without_or_with_wrong_csrf_is_rejected(lc_app):
    from urllib.parse import unquote

    co, _ = login_form(lc_app, "operator")
    for token in ("", "wrong"):
        r = co.post("/ui/jobs/create", data={"_csrf": token, "config_yaml": JOB_YAML}, headers={"Referer": "https://testserver/jobs"})
        assert r.status_code == 303 and "fok=0" in r.headers["location"] and "CSRF" in unquote(r.headers["location"])


def test_job_buttons_work_as_plain_forms_and_stop_asks_for_confirmation(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    co, _ = login_form(lc_app, "operator")
    page = co.get(f"/jobs/{jid}").text
    link = re.search(r'<a class="btn danger" href="(/confirm\?p=[^"]+)"[^>]*>Остановить</a>', page)           # подтверждение — отдельная страница
    assert link and '<details class="confirm"' not in page
    ask = co.get(link.group(1).replace("&amp;", "&"))
    assert ask.status_code == 200 and "Вы уверены?" in ask.text and "Остановить немедленно" in ask.text and "refresh" not in ask.text
    assert 'name="_back" value="/jobs/%d"' % jid in ask.text and 'action="/ui/jobs/%d/stop"' % jid in ask.text
    r = form(co, f"/ui/jobs/{jid}/pause", {}, referer=f"https://testserver/jobs/{jid}")
    assert r.status_code == 303 and r.headers["location"].startswith(f"/jobs/{jid}?flash=") and "fok=1" in r.headers["location"]
    assert "pausing" in co.get(r.headers["location"]).text or "паузу" in co.get(r.headers["location"]).text
    again = form(co, f"/ui/jobs/{jid}/start", {}, referer=f"https://testserver/jobs/{jid}")
    assert again.status_code == 303 and "fok=0" in again.headers["location"]                      # недопустимое действие — сообщение об ошибке


def test_logout_is_a_plain_form_and_ends_the_session(lc_app):
    co, _ = login_form(lc_app, "viewer")
    assert 'action="/logout"' in co.get("/").text
    r = form(co, "/logout", {})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert co.get("/").status_code == 303


def test_json_api_for_ui_handlers_still_works(lc_app):
    """Мост не мешает прямым JSON-запросам (скрипты, автотесты)."""
    co, _ = login_form(lc_app, "operator")
    r = co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers={"X-CSRF-Token": csrf_of(co)})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["redirect"].startswith("/jobs/")


def test_every_page_is_script_free(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    for path in ("/", "/workers", f"/workers/{wid}", "/workers/new", "/jobs", f"/jobs/{jid}", "/items", "/library", "/logs", "/audit",
                 "/system", "/users", "/traces", "/login"):
        r = ca.get(path)
        assert r.status_code == 200, path
        low = r.text.lower()
        assert "<script" not in low and "javascript:" not in low and " onclick=" not in low and " onchange=" not in low, path
        assert "script-src 'none'" in r.headers["content-security-policy"], path
    for path in ("/ssh", f"/ssh/{wid}"):
        r = ca.get(path)
        assert r.status_code == 200, path
        low = r.text.lower()
        assert not re.search(r"<script(?![^>]*\bsrc=['\"]/static/ssh\.js)", low), path
        assert "javascript:" not in low and " onclick=" not in low and " onchange=" not in low, path
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert ca.get("/static/ssh.js").status_code == 200
    css = ca.get("/static/app.css").text
    assert ':root[data-theme="sakura"] .top { z-index: 5; }' in css
    assert ':root[data-theme="sakura"] main { position: relative; z-index: 1; }' in css


class FakeSsh:
    """Подставной SSH-сервер: считает подключения и отвечает как оболочка (проба при подключении и обёрнутая команда)."""

    def __init__(self):
        self.cmds: list[str] = []
        self.connects = 0
        outer = self

        class Conn:
            async def run(self, cmd, check=False, **kw):
                outer.cmds.append(cmd)
                if cmd == sshc.PROBE:
                    return SimpleNamespace(exit_status=0, stdout="downloader@worker-1\n/home/downloader\nLinux 6.1.0\n", stderr="")
                return SimpleNamespace(exit_status=0, stdout=f"Filesystem 10G\n\n{sshc.MARK}/data\n0\n", stderr="")

            def close(self):
                outer.cmds.append("closed")

        class Connector:
            async def connect(self, target):
                outer.connects += 1
                return Conn()

        self.connector = Connector()


def _state_of(html: str) -> str:
    return re.search(r'name="state" value="([^"]+)"', html).group(1)


def _screen(html: str) -> str:
    """Что видит пользователь в окне терминала: текст без разметки (приглашение user@host:~$ собирается из цветных частей)."""
    import html as h

    inner = html.split('<span class="termscreen">', 1)[1].split("</label>", 1)[0]
    inner = re.sub(r"<datalist.*?</datalist>", "", inner, flags=re.S)
    return h.unescape(re.sub(r"<[^>]+>", "", inner))


def test_ssh_console_connects_only_on_button_runs_commands_in_a_session_and_is_audited(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    co, _ = login_form(lc_app, "operator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector

    # открытие страниц не подключает ни к одному серверу; подключение — отдельной кнопкой рядом с выпадающим списком серверов
    for path in ("/ssh", f"/ssh/{wid}", "/workers"):
        page = ca.get(path).text
        assert 'action="/ui/ssh/connect"' in page and f'<option value="{wid}"' in page and "Подключиться по SSH" in page, path
    assert "Не подключено" in ca.get(f"/ssh/{wid}").text and 'name="state"' not in ca.get(f"/ssh/{wid}").text
    assert f"/ui/ssh/{wid}/connect" in ca.get("/workers").text                                   # кнопка «SSH» на карточке сервера
    assert ca.get(f"/ssh?w={wid}", follow_redirects=False).headers["location"] == f"/ssh/{wid}"
    assert fake.connects == 0
    assert 'href="/ssh"' not in co.get("/workers").text and "Подключиться по SSH" not in co.get("/workers").text   # только администратору

    assert form(co, "/ui/ssh/connect", {"worker": str(wid)}).status_code == 303                  # оператору нельзя: сообщение об отказе
    assert form(co, f"/ui/ssh/{wid}/run", {"command": "df -h"}).status_code == 303
    assert fake.connects == 0

    opened = form(ca, "/ui/ssh/connect", {"worker": str(wid)})
    assert opened.status_code == 200 and "Подключено к w1" in opened.text and "downloader@worker-1:~$" in _screen(opened.text)   # домашний каталог — «~», как в bash
    assert "Linux 6.1.0" in opened.text and 'src="/static/ssh.js' in opened.text and "<script>" not in opened.text.lower() and fake.connects == 1 and fake.cmds == [sshc.PROBE]   # соединение остаётся открытым

    ok = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h /data", "state": _state_of(opened.text)})
    assert ok.status_code == 200 and "Filesystem 10G" in ok.text and "код выхода" not in ok.text   # как в настоящей консоли: служебных строк нет
    assert "downloader@worker-1:~$ df -h /data\nFilesystem 10G" in _screen(ok.text)               # приглашение, команда и вывод — как в терминале
    assert _screen(ok.text).rstrip().endswith("downloader@worker-1:/data$")                         # каталог запомнен между командами
    assert fake.cmds[1].startswith("cd -- /home/downloader") and "\ndf -h /data\n" in fake.cmds[1]
    again = form(ca, f"/ui/ssh/{wid}/run", {"quick": "uptime", "state": _state_of(ok.text)})
    assert "df -h /data" in again.text and again.text.count("Filesystem 10G") == 2               # история экрана сохраняется
    assert fake.cmds[-1].startswith("cd -- /data") and "\nuptime\n" in fake.cmds[-1]
    assert fake.connects == 1                                                                    # команды идут по уже открытому соединению, без нового входа

    n = len(fake.cmds)
    denied = form(ca, f"/ui/ssh/{wid}/run", {"command": "rm -rf /", "state": _state_of(again.text)})
    assert denied.status_code == 200 and "заблокирована политикой" in denied.text and len(fake.cmds) == n   # на сервер даже не ходили

    assert "Сначала нажмите" in form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h"}).text        # без подключения команда не выполняется
    token = _state_of(again.text)
    bad = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": token[:-1] + ("0" if token[-1] != "0" else "1")})
    assert "Сеанс не найден" in bad.text and len(fake.cmds) == n                                  # подделанное состояние отвергается
    mine = sshc.unpack("test-secret", token)
    assert mine and mine["w"] == str(wid)

    cleared = form(ca, f"/ui/ssh/{wid}/clear", {"state": token})
    assert cleared.status_code == 200 and "Filesystem 10G" not in cleared.text and 'class="t-entry"' not in cleared.text
    gone = form(ca, f"/ui/ssh/{wid}/disconnect", {"state": token})
    assert gone.status_code == 303 and gone.headers["location"].startswith(f"/ssh/{wid}?flash=")
    assert fake.cmds[-1] == "closed" and len(lc_app.state.ssh_pool) == 0                          # «Отключиться» закрывает соединение
    with Session(engine) as s:
        rows = s.query(m.AuditLog).filter(m.AuditLog.action.like("ssh.%")).order_by(m.AuditLog.id).all()
    assert [a.action for a in rows] == ["ssh.open", "ssh.command", "ssh.command", "ssh.command_denied", "ssh.close"]
    assert len({a.details["session"] for a in rows}) == 1 and rows[-1].details["reason"] == "client_closed"


def test_ssh_console_session_expires_and_cannot_be_reused_by_another_user_or_server(lc_app, engine):
    import time

    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, "/ui/ssh/connect", {"worker": str(wid)}).text)
    raw = sshc.unpack("test-secret", st)
    assert raw and raw["u"] > 0
    idle = sshc.pack("test-secret", {**raw, "t": time.time() - 100000})
    r = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": idle})
    assert "простоя" in r.text and 'name="state"' not in r.text
    old = sshc.pack("test-secret", {**raw, "t0": time.time() - 100000})
    assert "лимит времени" in form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": old}).text
    foreign = sshc.pack("test-secret", {**raw, "u": raw["u"] + 1})
    assert "Сеанс не найден" in form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": foreign}).text
    other = sshc.pack("test-secret", {**raw, "w": "00000000-0000-0000-0000-000000000001"})
    assert "Сеанс не найден" in form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": other}).text
    assert "Сеанс не найден" in form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": sshc.pack("другой-ключ", raw)}).text
    assert not any("df -h" in c for c in fake.cmds)                                               # ни одна из подделок до сервера не дошла
    with Session(engine) as s:
        closed = [a for a in s.query(m.AuditLog).filter_by(action="ssh.close")]
    assert sorted(a.details["reason"] for a in closed) == ["idle_timeout", "max_session"]


def test_ssh_console_reports_unreachable_server_and_multiline_commands(lc_app, engine):
    from lc_coordinator.ssh.gateway import GatewayError

    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")

    class Down:
        async def connect(self, target):
            raise GatewayError("не удалось подключиться: TimeoutError")

    lc_app.state.ssh_connector = Down()
    r = form(ca, "/ui/ssh/connect", {"worker": str(wid)})
    assert r.status_code == 502 and "Не удалось подключиться к w1" in r.text and 'name="state"' not in r.text
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, f"/ui/ssh/{wid}/connect", {}).text)
    r = ca.post(f"/ui/ssh/{wid}/run", json={"command": "df -h\nrm file", "state": st}, headers={"X-CSRF-Token": csrf_of(ca)})
    assert "в одной строке" in r.text and not any("rm file" in c for c in fake.cmds)
    assert form(ca, "/ui/ssh/connect", {"worker": ""}).status_code == 422
    assert ca.get("/ssh/00000000-0000-0000-0000-000000000000").status_code == 404


def _confirm_for(client, path):
    html = client.get(path).text
    m_ = re.search(r'href="(/confirm\?p=[^"]+)"', html)
    return m_.group(1).replace("&amp;", "&") if m_ else None


def test_confirmation_page_is_signed_has_no_auto_refresh_and_returns_to_the_job(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    co, _ = login_form(lc_app, "operator")
    url = _confirm_for(co, f"/jobs/{jid}")
    assert url
    ok = co.get(url)
    assert ok.status_code == 200 and "http-equiv" not in ok.text and "Да, выполнить" in ok.text
    tampered = url.replace("p=", "p=A", 1)
    bad = co.get(tampered)
    assert bad.status_code == 200 and "Ссылка недействительна" in bad.text and 'action="/ui/' not in bad.text
    bad2 = co.get(re.sub(r"s=[0-9a-f]+", "s=" + "0" * 32, url))
    assert "Ссылка недействительна" in bad2.text
    anon = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert anon.get(url).status_code == 303                                                         # без входа страница недоступна
    r = co.post(f"/ui/jobs/{jid}/stop", data={"_csrf": csrf_of(co), "_back": f"/jobs/{jid}"}, headers={"Referer": "https://testserver" + url})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/jobs/{jid}?flash=")         # вернулись на задание, а не на страницу подтверждения
    evil = co.post(f"/ui/jobs/{jid}/start", data={"_csrf": csrf_of(co), "_back": "//evil.example/x"}, headers={"Referer": "https://testserver/jobs"})
    assert evil.status_code == 303 and evil.headers["location"].startswith("/jobs?") and "evil" not in evil.headers["location"]


def test_live_refresh_can_be_paused_from_the_page(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    for path in ("/", "/workers", f"/workers/{wid}"):
        on = c.get(path).text
        assert 'http-equiv="refresh" content="4;url=' in on and "live=0" in on, path
        sep = "&" if "?" in path else "?"
        off = c.get(f"{path}{sep}live=0").text
        assert "http-equiv" not in off and "Включить автообновление" in off, path
    assert "<details" not in c.get("/workers").text                                                 # на живой странице нет блоков, которые схлопывало бы обновление


def test_server_cards_are_compact_and_details_open_by_link_and_survive_auto_refresh(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    page = c.get("/workers").text
    assert f'href="/workers?open={wid}"' in page and "Подробнее" in page and "Развернуть все" in page
    assert "Heartbeat" not in page and "Диск I/O" not in page and 'class="tiles"' in page             # по умолчанию — только главные показатели
    assert "Процессор" in page and "Память" in page and "Текущий блок" in page
    one = c.get(f"/workers?open={wid}").text
    assert "Heartbeat" in one and "Диск I/O" in one and "Свернуть" in one and 'class="card srv open"' in one
    assert f'http-equiv="refresh" content="4;url=/workers?open={wid}"' in one                         # автообновление не сбрасывает раскрытие
    assert "live=0" in one and "&amp;live=0" in one or "&live=0" in one
    allv = c.get("/workers?open=all").text
    assert "Heartbeat" in allv and "Свернуть все" in allv and 'class="srv-more"' not in allv
    assert "Heartbeat" in c.get("/ui/f/workers").text                                                 # фрагмент отдаёт все показатели (раздел 11.2 ТЗ)
    assert c.get("/workers?open=%3Cscript%3E").status_code == 200 and "<script>" not in c.get("/workers?open=%3Cscript%3E").text


def test_ssh_console_behaves_like_a_shell_clear_exit_empty_enter_and_tilde_prompt(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, "/ui/ssh/connect", {"worker": str(wid)}).text)

    page = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": st})
    assert 'class="termwin"' in page.text and 'class="termbox"' in page.text and 'id="cmd"' in page.text   # одно окно: приглашение и ввод в одной строке
    assert '<span class="p-uh">downloader@worker-1</span>' in page.text and '<span class="p-dir">/data</span>' in page.text
    n = len(fake.cmds)
    empty = form(ca, f"/ui/ssh/{wid}/run", {"command": "", "state": _state_of(page.text)})              # пустой Enter — просто новое приглашение
    assert empty.status_code == 200 and "Введите команду" not in empty.text and len(fake.cmds) == n
    assert _screen(empty.text).count("downloader@worker-1:/data$") == 2

    cleared = form(ca, f"/ui/ssh/{wid}/run", {"command": "clear", "state": _state_of(empty.text)})      # clear — на сайте, на сервер не ходим
    assert cleared.status_code == 200 and "Filesystem 10G" not in cleared.text and len(fake.cmds) == n
    assert _screen(cleared.text).rstrip().endswith("downloader@worker-1:/data$")

    left = form(ca, f"/ui/ssh/{wid}/run", {"command": "exit", "state": _state_of(cleared.text)})         # exit закрывает сеанс, как в bash
    assert left.status_code == 303 and left.headers["location"].startswith(f"/ssh/{wid}?flash=")
    assert [c for c in fake.cmds if c != "closed"] == fake.cmds[:n] and fake.cmds[-1] == "closed"          # exit не ходит на сервер, а закрывает соединение
    with Session(engine) as s:
        assert [a.action for a in s.query(m.AuditLog).filter(m.AuditLog.action.like("ssh.%")).order_by(m.AuditLog.id)] == [
            "ssh.open", "ssh.command", "ssh.close"]                                                      # clear и пустая строка в аудит не попадают


def test_prompt_directory_is_shown_like_bash():
    assert sshc.tilde("/home/u", "/home/u") == "~" and sshc.tilde("/home/u/videos/a", "/home/u") == "~/videos/a"
    assert sshc.tilde("/data/videos", "/home/u") == "/data/videos" and sshc.tilde("/home/user2", "/home/u") == "/home/user2"
    assert sshc.tilde("/", "/") == "/" and sshc.tilde("/x", "") == "/x" and sshc.tilde(None, None) == "/"


def test_ssh_console_reconnects_when_the_kept_connection_died_and_runs_the_command_once(lc_app, engine):
    import asyncssh

    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, "/ui/ssh/connect", {"worker": str(wid)}).text)
    pooled = next(iter(lc_app.state.ssh_pool._c.values()))[0]

    async def dead(cmd, check=False, **kw):                                  # сервер перезагрузили, пока сеанс простаивал
        raise asyncssh.ChannelOpenError(2, "connection lost")

    pooled.run = dead
    r = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h", "state": st})
    assert r.status_code == 200 and "Filesystem 10G" in r.text and fake.connects == 2                  # открыто новое соединение
    assert sum(1 for c in fake.cmds if "\ndf -h\n" in c) == 1                                          # команда выполнена ровно один раз


def test_ssh_console_shows_shell_errors_like_a_normal_terminal(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, "/ui/ssh/connect", {"worker": str(wid)}).text)
    pooled = next(iter(lc_app.state.ssh_pool._c.values()))[0]

    async def not_found(cmd, check=False, **kw):
        return SimpleNamespace(exit_status=0, stdout=f"bash: line 2: foo: command not found\n\n{sshc.MARK}/home/downloader\n127\n", stderr="")

    pooled.run = not_found
    screen = _screen(form(ca, f"/ui/ssh/{wid}/run", {"command": "foo", "state": st}).text)
    assert "bash: foo: command not found" in screen and "line 2" not in screen


def test_ssh_console_runs_commands_via_fetch_without_page_reload(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    fake = FakeSsh()
    lc_app.state.ssh_connector = fake.connector
    st = _state_of(form(ca, "/ui/ssh/connect", {"worker": str(wid)}).text)
    hdr = {"X-CSRF-Token": csrf_of(ca), "X-Requested-With": "fetch"}

    r1 = ca.post(f"/ui/ssh/{wid}/run", json={"command": "df -h", "state": st}, headers=hdr)
    assert r1.status_code == 200 and r1.headers["content-type"].startswith("application/json")
    d1 = r1.json()
    assert d1["ok"] and d1["connected"] and d1["cwd_tilde"] == "/data"
    assert d1["hist"][-1]["cmd"] == "df -h" and "Filesystem 10G" in d1["hist"][-1]["out"]

    r2 = ca.post(f"/ui/ssh/{wid}/run", json={"command": "", "quick": "uptime", "state": d1["state"]}, headers=hdr)
    assert r2.status_code == 200 and len(r2.json()["hist"]) == 2 and fake.connects == 1

    clr = ca.post(f"/ui/ssh/{wid}/clear", json={"state": r2.json()["state"]}, headers=hdr)
    assert clr.status_code == 200 and clr.json()["hist"] == [] and clr.json()["connected"]

    ex = ca.post(f"/ui/ssh/{wid}/run", json={"command": "exit", "state": clr.json()["state"]}, headers=hdr)
    assert ex.status_code == 200 and ex.json()["redirect"].startswith(f"/ssh/{wid}")
    assert fake.cmds[-1] == "closed"
