"""Подключение сервера на сайте по логину и паролю: форма → фоновая задача → страница прогресса; пароли нигде не сохраняются."""
import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.api import workers as wapi
from lc_coordinator.ssh import onboard as ob
from lc_coordinator.web import onboarding
from tests.integration.test_nojs import form
from tests.integration.test_web import login_form

PASSWORD = "S3cret-пароль"
BODY = {"name": "teacher-1", "host": "203.0.113.10", "user": "student", "password": PASSWORD, "threads": "4"}


@pytest.fixture()
def flow(monkeypatch):
    """Подставляет подготовку сервера и установку агента (настоящие ходят по SSH) и запоминает, с чем их вызвали."""
    calls: dict = {"prepare_ok": True, "deploy": {"ok": True, "registered": True, "mode": "systemd", "build_id": "b1", "steps": [], "error": None}}

    async def fake_prepare(**kw):
        calls["kw"] = kw
        await kw["report"]("connect", "Вход по паролю", "ok", "Вошли как student@203.0.113.10. Отпечаток сервера: SHA256:abc")
        await kw["report"]("key", "Ключ координатора", "ok", "Ключ добавлен в authorized_keys")
        if not calls["prepare_ok"]:
            return ob.Prepared(ok=False, host=kw["host"], error="Неверный логин или пароль.")
        return ob.Prepared(ok=True, host=kw["host"], storage_path="/home/student/videos", coordinator_ok=True)

    async def fake_deploy(worker_id, request, wait_s, user, s):
        calls["deployed"] = (str(worker_id), wait_s, user.username, request.client.host)
        return calls["deploy"]

    monkeypatch.setattr(ob, "prepare_server", fake_prepare)
    monkeypatch.setattr(onboarding, "_public_key", lambda connector: "ssh-ed25519 AAAAFAKE lc-coordinator")
    monkeypatch.setattr(wapi, "deploy_agent", fake_deploy)
    return calls


def start(client, body=None):
    r = form(client, "/ui/servers/onboard", body or BODY, referer="https://testserver/workers/new")
    return r, r.headers["location"].split("?")[0]


def test_form_registers_server_installs_agent_and_never_stores_passwords(lc_app, engine, flow):
    ca, _ = login_form(lc_app, "administrator")
    r, url = start(ca, {**BODY, "sudo_password": "sudo-секрет", "tailscale_key": "tskey-auth-kABCDEFGH123-abcdefghijklmnop"})
    assert r.status_code == 303 and url.startswith("/workers/onboard/") and "fok=1" in r.headers["location"]
    page = ca.get(url)
    assert page.status_code == 200 and "Вход по паролю" in page.text and "Ключ координатора" in page.text and "Установка агента" in page.text
    assert "Сервер подключён" in page.text and 'http-equiv="refresh"' not in page.text and "<script" not in page.text
    kw = flow["kw"]
    assert kw["password"] == PASSWORD and kw["sudo_password"] == "sudo-секрет" and kw["user"] == "student" and kw["port"] == 22
    assert kw["key_ref"] == "/run/secrets/worker-key" and kw["name"] == "teacher-1" and kw["public_key"].startswith("ssh-ed25519 ")
    assert kw["tailscale_key"].startswith("tskey-auth-") and kw["host"] == "203.0.113.10"
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="teacher-1").one()
        assert (w.host, w.ssh_user, w.storage_path, w.threads, w.ssh_key_ref) == ("203.0.113.10", "student", "/home/student/videos", 4, "/run/secrets/worker-key")
        dump = " ".join(str((a.action, a.details)) for a in s.query(m.AuditLog)) + " ".join(str((e.message, e.data)) for e in s.query(m.Event))
        assert PASSWORD not in dump and "sudo-секрет" not in dump and "tskey-auth" not in dump                # пароли и ключи нигде не сохраняются
        acts = [a.action for a in s.query(m.AuditLog).order_by(m.AuditLog.id)]
        assert "server.onboard" in acts and "server.register" in acts
        assert str(w.id) == flow["deployed"][0] and flow["deployed"][1:3] == (90.0, "administrator")
    assert f'href="/workers/{w.id}"' in page.text and "К списку серверов" in page.text


def test_progress_page_is_available_immediately_before_the_first_step_finishes(lc_app, engine, flow, monkeypatch):
    """Регрессия: страница открывалась раньше первой записи (вход на сервер медленный) и отвечала «подключение не найдено»."""
    async def never(*a, **kw):                                                                             # фоновая задача ещё не успела ничего записать
        return None

    monkeypatch.setattr(onboarding, "run_onboarding", never)
    ca, _ = login_form(lc_app, "administrator")
    r, url = start(ca)
    page = ca.get(url)
    assert page.status_code == 200 and "Подключаюсь к student@203.0.113.10:22" in page.text and 'class="ob-step info"' in page.text
    assert 'http-equiv="refresh" content="2;url=' in page.text and "Сервер подключён" not in page.text


def test_preparation_failure_is_shown_and_server_is_not_registered(lc_app, engine, flow):
    flow["prepare_ok"] = False
    ca, _ = login_form(lc_app, "administrator")
    _, url = start(ca)
    page = ca.get(url).text
    assert "Подключить не удалось" in page and "Неверный логин или пароль" in page and "deployed" not in flow
    with Session(engine) as s:
        assert s.query(m.Worker).filter_by(name="teacher-1").count() == 0


def test_agent_install_failure_keeps_the_server_in_the_list_with_a_hint(lc_app, engine, flow):
    flow["deploy"] = {"ok": False, "registered": False, "mode": None, "build_id": "b1", "steps": [], "error": "pip: нет доступа в интернет"}
    ca, _ = login_form(lc_app, "administrator")
    _, url = start(ca)
    page = ca.get(url).text
    assert "Подключить не удалось" in page and "нет доступа в интернет" in page and "Подключить агента" in page
    with Session(engine) as s:
        assert s.query(m.Worker).filter_by(name="teacher-1").count() == 1


def test_agent_installed_but_not_yet_connected_is_a_warning(lc_app, engine, flow):
    flow["deploy"] = {"ok": True, "registered": False, "mode": "nohup", "build_id": "b1", "steps": [], "error": None}
    ca, _ = login_form(lc_app, "administrator")
    _, url = start(ca)
    assert "есть замечания" in ca.get(url).text and "ещё не связался с координатором" in ca.get(url).text


def test_progress_page_refreshes_itself_until_the_result_is_ready_and_escapes_text(lc_app, engine):
    ca, _ = login_form(lc_app, "administrator")

    def ev(step, status, detail=""):
        return m.Event(op="onboard", component="coordinator", message="x", data={"sid": "sid123", "name": "t1", "step": step,
                                                                                   "title": step, "status": status, "detail": detail})
    with Session(engine) as s:
        s.add_all([ev("connect", "ok", "<script>alert(1)</script>"), ev("python", "info")])
        s.commit()
    page = ca.get("/workers/onboard/sid123")
    assert page.status_code == 200 and 'http-equiv="refresh" content="2;url=/workers/onboard/sid123"' in page.text
    assert 'class="ob-step info"' in page.text                                                             # шаг ещё выполняется (крутится индикатор)
    assert "<script>alert(1)" not in page.text and "&lt;script&gt;" in page.text
    with Session(engine) as s:
        s.add_all([ev("python", "ok", "Python 3.12"), ev("done", "ok", "готово")])
        s.commit()
    done = ca.get("/workers/onboard/sid123").text
    assert "http-equiv" not in done and "Сервер подключён" in done and "Python 3.12" in done
    assert ca.get("/workers/onboard/нет-такого").status_code == 404


def test_only_administrators_can_start_or_watch_and_input_is_validated(lc_app, engine, flow):
    from urllib.parse import unquote

    co, _ = login_form(lc_app, "operator")
    cv, _ = login_form(lc_app, "viewer")
    ca, _ = login_form(lc_app, "administrator")
    for c in (co, cv):
        assert form(c, "/ui/servers/onboard", BODY).status_code == 303 and "kw" not in flow
    assert co.get("/workers/onboard/abc").status_code == 403 and cv.get("/workers/onboard/abc").status_code == 403
    for field, value, text in (("name", "плохое имя", "Имя"), ("host", "bad host!", "Адрес"), ("user", "ro ot", "Логин"), ("port", "70000", "порт"),
                               ("tailscale_key", "not-a-key", "Tailscale"), ("coordinator_ts_ip", "10.0.0.1", "100.x.y.z")):
        r = form(ca, "/ui/servers/onboard", {**BODY, field: value})
        assert r.status_code == 303 and "fok=0" in r.headers["location"] and text in unquote(r.headers["location"]), field
    no_password = {k: v for k, v in BODY.items() if k != "password"}
    assert "fok=0" in form(ca, "/ui/servers/onboard", no_password).headers["location"]
    assert "kw" not in flow                                                                                  # ни одна проверка не дошла до подключения
    with Session(engine) as s:
        assert s.query(m.Worker).count() == 0


def test_new_server_page_offers_login_and_password_form_and_keeps_the_key_form(lc_app):
    ca, _ = login_form(lc_app, "administrator")
    page = ca.get("/workers/new").text
    assert 'action="/ui/servers/onboard"' in page and 'name="password" type="password"' in page and 'name="user"' in page
    assert 'name="tailscale_key" type="password"' in page and 'name="sudo_password" type="password"' in page and "Пароль и ключ нигде не сохраняются" in page
    assert '<textarea id="okey" name="private_key"' in page and 'name="key_passphrase" type="password"' in page and "Добавить агента" in page   # вход по приватному ключу
    assert 'action="/ui/servers/add"' in page and "<script" not in page                                       # прежняя форма (ключ сайта уже на сервере) на месте


def test_login_with_a_pasted_private_key_instead_of_a_password(lc_app, engine, flow):
    import asyncssh

    key = asyncssh.generate_private_key("ssh-ed25519")
    pem = key.export_private_key().decode()
    ca, _ = login_form(lc_app, "administrator")
    body = {k: v for k, v in BODY.items() if k != "password"}
    r, url = start(ca, {**body, "private_key": pem, "user": "root"})
    assert r.status_code == 303 and url.startswith("/workers/onboard/") and "fok=1" in r.headers["location"]
    kw = flow["kw"]
    assert kw["password"] is None and kw["user"] == "root" and kw["login_key"].export_public_key() == key.export_public_key()
    with Session(engine) as s:
        dump = " ".join(str((a.action, a.details)) for a in s.query(m.AuditLog)) + " ".join(str((e.message, e.data)) for e in s.query(m.Event))
        assert "PRIVATE KEY" not in dump and pem.splitlines()[1][:20] not in dump                               # ключ нигде не сохраняется
        assert any(a.details and a.details.get("auth") == "key" for a in s.query(m.AuditLog).filter_by(action="server.onboard"))


def test_private_key_is_validated_and_a_passphrase_is_supported(lc_app, engine, flow):
    from urllib.parse import unquote

    import asyncssh

    ca, _ = login_form(lc_app, "administrator")
    body = {k: v for k, v in BODY.items() if k != "password"}
    nothing = form(ca, "/ui/servers/onboard", body)
    assert "fok=0" in nothing.headers["location"] and "пароль или вставьте приватный ключ" in unquote(nothing.headers["location"])
    junk = form(ca, "/ui/servers/onboard", {**body, "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nне ключ\n-----END OPENSSH PRIVATE KEY-----"})
    assert "fok=0" in junk.headers["location"] and "Не удалось прочитать приватный ключ" in unquote(junk.headers["location"])
    assert "kw" not in flow
    key = asyncssh.generate_private_key("ssh-ed25519")
    protected = key.export_private_key(passphrase="фраза-123").decode()
    wrong = form(ca, "/ui/servers/onboard", {**body, "private_key": protected, "key_passphrase": "не та"})
    assert "fok=0" in wrong.headers["location"] and "kw" not in flow                                          # без верной парольной фразы ключ не читается
    ok = form(ca, "/ui/servers/onboard", {**body, "private_key": protected, "key_passphrase": "фраза-123"})
    assert ok.status_code == 303 and "fok=1" in ok.headers["location"] and flow["kw"]["login_key"] is not None


def test_reonboarding_existing_server_name_resets_token_for_fresh_deploy(lc_app, engine, flow):
    with Session(engine) as s:
        s.add(m.Worker(name="teacher-1", host="203.0.113.1", storage_path="/data/videos", token_hash="old-hash"))
        s.commit()

    seen = {}
    orig_deploy = wapi.deploy_agent

    async def check_deploy(worker_id, request, wait_s, user, s):
        seen["token_hash_before_deploy"] = s.get(m.Worker, worker_id).token_hash
        return await orig_deploy(worker_id, request, wait_s, user, s)

    ca, _ = login_form(lc_app, "administrator")
    from unittest.mock import patch

    with patch.object(wapi, "deploy_agent", side_effect=check_deploy):
        r, _ = start(ca)
    assert r.status_code == 303 and seen["token_hash_before_deploy"] is None


def test_via_worker_passes_jump_target_to_prepare_server(lc_app, engine, flow):
    import uuid as _uuid

    with Session(engine) as s:
        jw = m.Worker(name="worker-1", host="100.86.100.69", ssh_port=22, ssh_user="downloader",
                      ssh_key_ref="/run/secrets/worker-key", storage_path="/data/videos")
        s.add(jw)
        s.commit()
        jid = str(jw.id)

    ca, _ = login_form(lc_app, "administrator")
    assert 'name="via_worker"' in ca.get("/workers/new").text
    r, url = start(ca, {**BODY, "via_worker": jid, "tailscale_key": "tskey-auth-kABCDEFGH123-abcdefghijklmnop"})
    assert r.status_code == 303 and "fok=1" in r.headers["location"]
    assert flow["kw"]["jump_target"].host == "100.86.100.69" and flow["kw"]["jump_target"].name == "worker-1"

    bad = form(ca, "/ui/servers/onboard", {**BODY, "via_worker": str(_uuid.uuid4())})
    assert bad.status_code == 303 and "fok=0" in bad.headers["location"]


def test_self_enroll_command_issues_token_and_serves_bootstrap_script(lc_app, engine):
    import re as _re

    ca, _ = login_form(lc_app, "administrator")
    co, _ = login_form(lc_app, "operator")
    assert "/ui/servers/enroll-command" in ca.get("/workers/new").text
    assert form(co, "/ui/servers/enroll-command", {"name": "teacher-1"}).status_code == 303

    r = form(ca, "/ui/servers/enroll-command", {
        "name": "teacher-1", "threads": "6", "coordinator_url": "https://coordinator-tls:8443",
        "coordinator_ip": "100.80.123.94", "tailscale_key": "tskey-auth-kABCDEFGH123-abcdefghijklmnop",
    }, referer="https://testserver/workers/new")
    assert r.status_code == 200 and "<script" not in r.text and "style=" not in r.text
    assert "tailscale up --authkey=" in r.text and "--resolve coordinator-tls:8443:100.80.123.94" in r.text
    m_tok = _re.search(r"Authorization: Bearer ([A-Za-z0-9_-]+)", r.text)
    assert m_tok is not None
    tok = m_tok.group(1)

    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="teacher-1").one()
        wid = str(w.id)
        dump = " ".join(str((a.action, a.details)) for a in s.query(m.AuditLog))
        assert tok not in dump and "tskey-auth" not in dump

    # без токена или с неверным токеном — 401
    assert ca.get(f"/api/workers/{wid}/bootstrap").status_code == 401
    assert ca.get(f"/api/workers/{wid}/bootstrap", headers={"Authorization": "Bearer wrong"}).status_code == 401
    # с одноразовым токеном — скрипт установки
    boot = ca.get(f"/api/workers/{wid}/bootstrap", params={"coordinator_url": "https://coordinator-tls:8443",
                                                            "coordinator_ip": "100.80.123.94", "use_ca": 0},
                  headers={"Authorization": f"Bearer {tok}"})
    assert boot.status_code == 200 and boot.text.startswith("#!/bin/sh") and tok in boot.text and "100.80.123.94 coordinator-tls" in boot.text


def test_default_tailscale_authkey_is_used_when_form_leaves_it_blank(lc_app, engine, flow):
    from datetime import datetime, timezone

    lc_app.state.settings.tailscale_authkey = "tskey-auth-env-987654321"
    with Session(engine) as s:
        s.add(m.Worker(name="worker-1", host="100.86.100.69", status="online", ssh_port=22, ssh_user="downloader",
                       ssh_key_ref="/run/secrets/worker-key", storage_path="/data/videos",
                       last_heartbeat_at=datetime.now(timezone.utc)))
        s.commit()
    ca, _ = login_form(lc_app, "administrator")
    assert "задан на сервере координатора" in ca.get("/workers/new").text
    r, _ = start(ca, BODY)
    assert r.status_code == 303 and flow["kw"]["tailscale_key"] == "tskey-auth-env-987654321"
    assert [j.name for j in flow["kw"]["auto_jumps"]] == ["worker-1"]

    r_cmd = form(ca, "/ui/servers/enroll-command", {"name": "teacher-auto", "coordinator_url": "https://coordinator-tls:8443"},
                 referer="https://testserver/workers/new")
    assert r_cmd.status_code == 200 and "tskey-auth-env-987654321" in r_cmd.text
