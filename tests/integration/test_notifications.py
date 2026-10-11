"""Уведомления по почте и в мессенджеры (раздел 24, п. 9)."""
import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.secret_store import SecretProvider
from lc_coordinator.services import alerts, notify
from lc_coordinator.services.audit import emit_event


@pytest.fixture()
def sink(mock):
    httpx.delete(f"{mock}/_sink")
    yield mock
    httpx.delete(f"{mock}/_sink")


@pytest.fixture()
def smtp_sink():
    from aiosmtpd.controller import Controller

    box: list = []

    class H:
        async def handle_DATA(self, server, session, envelope):        # noqa: N802
            from email import message_from_bytes
            from email.policy import default

            msg = message_from_bytes(envelope.content, policy=default)
            box.append({"from": envelope.mail_from, "to": envelope.rcpt_tos, "subject": msg["Subject"],
                        "body": msg.get_body(preferencelist=("plain",)).get_content()})
            return "250 OK"

    from tests.conftest import _free_port

    port = _free_port()
    ctl = Controller(H(), hostname="127.0.0.1", port=port)
    ctl.start()
    yield port, box
    ctl.stop()


def mk_channel(s, kind, config, **kw):
    ch = m.NotificationChannel(name=kw.pop("name", f"{kind}-1"), kind=kind, config=notify.validate_config(kind, config),
                               min_level=kw.pop("min_level", "WARNING"), ops=kw.pop("ops", None), enabled=True)
    s.add(ch)
    s.flush()
    return ch


SECRETS = SecretProvider()


def test_config_validation_rejects_bad_input():
    with pytest.raises(ValueError, match="неизвестный тип"):
        notify.validate_config("pager", {})
    with pytest.raises(ValueError):
        notify.validate_config("email", {"smtp_host": "h", "from_addr": "bad", "to_addrs": ["a@b.c"]})
    with pytest.raises(ValueError):
        notify.validate_config("email", {"smtp_host": "h", "from_addr": "a@b.c", "to_addrs": ["x@y.z\r\nBcc: z@z.z"]})
    with pytest.raises(ValueError):
        notify.validate_config("webhook", {"url": "ftp://x/y"})
    with pytest.raises(ValueError):
        notify.validate_config("telegram", {"chat_id": "1"})                       # нет токена
    with pytest.raises(ValueError):
        notify.validate_config("webhook", {"url": "http://x/y", "unknown": 1})     # лишние поля запрещены
    ok = notify.validate_config("webhook", {"url": "http://x/y"})
    assert ok["format"] == "generic" and ok["secret_ref"] is None


def test_channel_api_admin_only_and_never_returns_secret_values(clients, engine, tmp_path):
    secret = tmp_path / "tg_token"
    secret.write_text("TOP-SECRET-TOKEN-123", encoding="utf-8")
    body = {"name": "tg", "kind": "telegram", "config": {"bot_token_ref": str(secret), "chat_id": "42"}}
    for role in ("viewer", "operator"):
        c, h = clients[role]
        assert c.get("/api/notifications/channels").status_code == 403
        assert c.post("/api/notifications/channels", json=body, headers=h).status_code == 403
    ca, ha = clients["administrator"]
    r = ca.post("/api/notifications/channels", json=body, headers=ha)
    assert r.status_code == 201
    assert "TOP-SECRET-TOKEN-123" not in r.text and r.json()["config"]["bot_token_ref"] == str(secret)
    assert "TOP-SECRET-TOKEN-123" not in ca.get("/api/notifications/channels").text
    assert ca.post("/api/notifications/channels", json=body, headers=ha).status_code == 409           # имя уникально
    assert ca.post("/api/notifications/channels", json={**body, "name": "x", "kind": "sms"}, headers=ha).status_code == 422
    assert ca.post("/api/notifications/channels", json={**body, "name": "y", "min_level": "LOUD"}, headers=ha).status_code == 422
    cid = r.json()["id"]
    assert ca.patch(f"/api/notifications/channels/{cid}", json={"enabled": False, "min_level": "error"}, headers=ha).json()["min_level"] == "ERROR"
    assert ca.delete(f"/api/notifications/channels/{cid}", headers=ha).status_code == 200
    with Session(engine) as s:
        assert {a.action for a in s.query(m.AuditLog)} >= {"notify.channel.create", "notify.channel.update", "notify.channel.delete"}
        assert "TOP-SECRET-TOKEN-123" not in json.dumps([a.details for a in s.query(m.AuditLog)])


def test_collect_filters_by_level_and_operation_and_is_idempotent(db_session):
    s = db_session
    mk_channel(s, "webhook", {"url": "http://x/y"}, name="warn", min_level="WARNING")
    mk_channel(s, "webhook", {"url": "http://x/y"}, name="errors-jobs", min_level="ERROR", ops=["job."])
    s.flush()
    assert notify.collect(s) == 0                                      # первый запуск: история не рассылается
    emit_event(s, level="ALERT", op="alert.open", message="сервер недоступен", error_code="worker_unreachable")
    emit_event(s, level="INFO", op="job.finish", message="задание завершено")
    emit_event(s, level="INFO", op="job.create", message="создано")                  # не входит в список по умолчанию
    emit_event(s, level="WARNING", op="lease.denied", message="шум")                 # не входит
    emit_event(s, level="ERROR", op="job.fail", message="сбой задания")
    s.flush()
    n = notify.collect(s)
    rows = s.query(m.Notification).order_by(m.Notification.id).all()
    names = {(s.get(m.NotificationChannel, r.channel_id).name, r.subject.split()[-1]) for r in rows}
    # warn: alert.open (ALERT), job.fail (ERROR); job.finish — INFO ниже порога WARNING
    # errors-jobs: ops=job., уровень ERROR -> job.fail; alert.open не по ops, job.finish ниже уровня
    assert names == {("warn", "alert.open"), ("warn", "job.fail"), ("errors-jobs", "job.fail")} and n == 3
    assert notify.collect(s) == 0 and s.query(m.Notification).count() == 3         # курсор: повторов нет


def test_resolve_events_pass_even_below_level(db_session):
    s = db_session
    mk_channel(s, "webhook", {"url": "http://x/y"}, min_level="ERROR")
    notify.collect(s)
    emit_event(s, level="INFO", op="alert.resolve", message="снято: low_disk")
    s.flush()
    assert notify.collect(s) == 1


def test_webhook_formats_and_signature(db_session, sink, tmp_path):
    s = db_session
    key = tmp_path / "wh_key"
    key.write_text("shared-secret", encoding="utf-8")
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook", "secret_ref": str(key)}, name="gen")
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook", "format": "slack"}, name="slack")
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook", "format": "discord"}, name="discord")
    notify.collect(s)
    emit_event(s, level="ALERT", op="alert.open", message="Диск почти полон", error_code="low_disk", job_id=7)
    s.flush()
    notify.collect(s)
    res = notify.deliver(s, SECRETS)
    assert res == {"sent": 3, "failed": 0, "retry": 0}
    got = httpx.get(f"{sink}/_sink/webhook").json()
    assert len(got) == 3
    by_fmt = {("text" in g["json"]) * 1 + ("content" in g["json"]) * 2 + ("subject" in g["json"]) * 4: g for g in got}
    generic, slack, discord = by_fmt[4], by_fmt[1], by_fmt[2]
    assert generic["json"]["level"] == "ALERT" and "Диск почти полон" in generic["json"]["body"] and "задание: 7" in generic["json"]["body"]
    mac = hmac.new(b"shared-secret", generic["raw"].encode(), hashlib.sha256).hexdigest()
    assert generic["headers"]["x-lc-signature"] == f"sha256={mac}"                  # получатель может проверить подлинность
    assert "Диск почти полон" in slack["json"]["text"] and "Диск почти полон" in discord["json"]["content"]
    assert "x-lc-signature" not in slack["headers"]


def test_telegram_message(db_session, sink, tmp_path):
    s = db_session
    tok = tmp_path / "tok"
    tok.write_text("123:ABC", encoding="utf-8")
    mk_channel(s, "telegram", {"bot_token_ref": str(tok), "chat_id": "-100500", "api_base": sink})
    notify.collect(s)
    emit_event(s, level="ERROR", op="job.fail", message="задание упало", job_id=3)
    s.flush()
    notify.collect(s)
    assert notify.deliver(s, SECRETS)["sent"] == 1
    got = httpx.get(f"{sink}/_sink/telegram").json()
    assert got[0]["token"] == "123:ABC" and got[0]["chat_id"] == "-100500" and "задание упало" in got[0]["text"]


def test_email_via_smtp(db_session, smtp_sink):
    port, box = smtp_sink
    s = db_session
    mk_channel(s, "email", {"smtp_host": "127.0.0.1", "smtp_port": port, "security": "none", "from_addr": "lc@example.org",
                            "to_addrs": ["ops@example.org", "dev@example.org"]})
    notify.collect(s)
    emit_event(s, level="ALERT", op="alert.open", message="Нет heartbeat от agent-2", worker_id=None)
    s.flush()
    notify.collect(s)
    assert notify.deliver(s, SECRETS)["sent"] == 1
    assert len(box) == 1 and box[0]["to"] == ["ops@example.org", "dev@example.org"] and box[0]["from"] == "lc@example.org"
    assert "[ALERT]" in box[0]["subject"] and "Нет heartbeat от agent-2" in box[0]["body"]


def test_failed_delivery_is_retried_with_backoff_then_gives_up(db_session, sink):
    s = db_session
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook"})
    notify.collect(s)
    emit_event(s, level="ALERT", op="alert.open", message="x")
    s.flush()
    notify.collect(s)
    httpx.post(f"{sink}/_sink/mode", json={"fail": 100})
    now = s.scalar(__import__("sqlalchemy").select(__import__("sqlalchemy").func.clock_timestamp()))
    t = now
    for attempt in range(1, notify.MAX_ATTEMPTS):
        res = notify.deliver(s, SECRETS, now=t)
        assert res == {"sent": 0, "failed": 0, "retry": 1}
        n = s.query(m.Notification).one()
        assert n.attempts == attempt and n.status == "pending" and "HTTP 500" in n.last_error
        assert n.next_try_at == t + timedelta(seconds=notify.BACKOFF_S[attempt - 1])
        assert notify.deliver(s, SECRETS, now=t) == {"sent": 0, "failed": 0, "retry": 0}       # раньше срока не пытаемся
        t = n.next_try_at
    assert notify.deliver(s, SECRETS, now=t) == {"sent": 0, "failed": 1, "retry": 0}
    n = s.query(m.Notification).one()
    assert n.status == "failed" and n.attempts == notify.MAX_ATTEMPTS
    assert s.query(m.Event).filter_by(op="notify.failed").count() == 1


def test_delivery_recovers_after_transient_error(db_session, sink):
    s = db_session
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook"})
    notify.collect(s)
    emit_event(s, level="ALERT", op="alert.open", message="x")
    s.flush()
    notify.collect(s)
    httpx.post(f"{sink}/_sink/mode", json={"fail": 1})
    assert notify.deliver(s, SECRETS)["retry"] == 1
    n = s.query(m.Notification).one()
    assert notify.deliver(s, SECRETS, now=n.next_try_at)["sent"] == 1
    assert s.query(m.Notification).one().status == "sent" and len(httpx.get(f"{sink}/_sink/webhook").json()) == 1


def test_missing_secret_is_a_delivery_error_not_a_crash(db_session, tmp_path):
    s = db_session
    mk_channel(s, "telegram", {"bot_token_ref": str(tmp_path / "нет"), "chat_id": "1"})
    notify.collect(s)
    emit_event(s, level="ALERT", op="alert.open", message="x")
    s.flush()
    notify.collect(s)
    assert notify.deliver(s, SECRETS)["retry"] == 1
    assert "недоступен" in s.query(m.Notification).one().last_error


def test_test_endpoint_reports_result_synchronously(clients, sink, engine):
    ca, ha = clients["administrator"]
    ok = ca.post("/api/notifications/channels", headers=ha, json={
        "name": "w", "kind": "webhook", "config": {"url": f"{sink}/_sink/webhook"}}).json()["id"]
    bad = ca.post("/api/notifications/channels", headers=ha, json={
        "name": "b", "kind": "webhook", "config": {"url": "http://127.0.0.1:1/x", "timeout_s": 1}}).json()["id"]
    assert ca.post(f"/api/notifications/channels/{ok}/test", headers=ha).json() == {"ok": True, "error": None}
    r = ca.post(f"/api/notifications/channels/{bad}/test", headers=ha).json()
    assert r["ok"] is False and "webhook" in r["error"]
    assert httpx.get(f"{sink}/_sink/webhook").json()[0]["json"]["subject"].startswith("LabCrawler [TEST]")


def test_real_alert_lifecycle_notifies_open_and_resolve(db_session, sink):
    s = db_session
    w = m.Worker(name="w1", host="h", storage_path="/d", status="online")
    s.add(w)
    s.flush()
    mk_channel(s, "webhook", {"url": f"{sink}/_sink/webhook"})
    notify.collect(s)
    assert alerts.set_unreachable(s, w, True, "(тест)")
    s.flush()
    assert alerts.set_unreachable(s, w, True) is False                          # открытое предупреждение не дублируется
    assert alerts.set_unreachable(s, w, False)
    s.flush()
    notify.collect(s)
    assert notify.deliver(s, SECRETS)["sent"] == 2
    subjects = [g["json"]["subject"] for g in httpx.get(f"{sink}/_sink/webhook").json()]
    assert any("alert.open" in x for x in subjects) and any("alert.resolve" in x for x in subjects)
