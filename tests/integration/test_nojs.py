"""Сайт без JavaScript: формы, мост «форма → JSON-обработчик → перенаправление», подтверждения, токены, команда по SSH."""
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.web import formbridge as fb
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
                 "/system", "/traces", f"/ssh/{wid}", "/login"):
        r = ca.get(path)
        assert r.status_code == 200, path
        low = r.text.lower()
        assert "<script" not in low and "javascript:" not in low and " onclick=" not in low and " onchange=" not in low, path
        assert "script-src 'none'" in r.headers["content-security-policy"], path


def test_ssh_command_goes_through_policy_audit_and_role(lc_app, engine, monkeypatch):
    jid, wid = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    co, _ = login_form(lc_app, "operator")
    seen = []

    class Conn:
        async def run(self, cmd, check=False):
            seen.append(cmd)
            return SimpleNamespace(exit_status=0, stdout="Filesystem 10G\n", stderr="")

        def close(self):
            seen.append("closed")

    class Connector:
        async def connect(self, target):
            return Conn()

    lc_app.state.ssh_connector = Connector()
    assert form(co, f"/ui/ssh/{wid}/run", {"command": "df -h"}).status_code == 303                 # оператору нельзя: сообщение об отказе
    assert seen == []
    ok = form(ca, f"/ui/ssh/{wid}/run", {"command": "df -h /data"})
    assert ok.status_code == 200 and "Filesystem 10G" in ok.text and "код выхода 0" in ok.text and seen == ["df -h /data", "closed"]
    denied = form(ca, f"/ui/ssh/{wid}/run", {"command": "rm -rf /"})
    assert denied.status_code == 200 and "заблокирована политикой" in denied.text and "rm -rf /" not in "".join(seen[2:])
    with Session(engine) as s:
        acts = [a.action for a in s.query(m.AuditLog).filter(m.AuditLog.action.like("ssh.%")).order_by(m.AuditLog.id)]
    assert acts == ["ssh.command", "ssh.command_denied"]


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
