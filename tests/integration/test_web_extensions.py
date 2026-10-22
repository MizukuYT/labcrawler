"""Веб-интерфейс расширений раздела 24: сводка задания, трассировка, страница «Система»."""
import re

import pytest
from sqlalchemy.orm import Session

from lc_common.tracing import new_span_id, new_trace_id
from lc_coordinator import models as m
from tests.conftest import JOB_YAML


def create_job(clients):
    co, ho = clients["operator"]
    r = co.post("/api/jobs", json={"name": "ui", "config_yaml": JOB_YAML + ""}, headers=ho)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def ui_post(client, path, body=None):
    c, h = client
    return c.post(path, json=body or {}, headers=h)


def seed_trace(engine, job_id=None):
    tid = new_trace_id()
    root = tid[:16]
    from datetime import datetime, timedelta, timezone

    t0 = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add_all([
            m.TraceSpan(trace_id=tid, span_id=root, parent_id=None, name="POST /api/workers/{worker_id}/lease",
                        service="coordinator", started_at=t0, duration_ms=12.0, job_id=job_id, chunk_id=5, attrs={"attempt": 1}),
            m.TraceSpan(trace_id=tid, span_id=new_span_id(), parent_id=root, name="agent.chunk", service="agent:w1",
                        started_at=t0 + timedelta(milliseconds=20), duration_ms=800.0, job_id=job_id, chunk_id=5),
            m.TraceSpan(trace_id=tid, span_id=new_span_id(), parent_id=root, name="agent.download", service="agent:w1",
                        started_at=t0 + timedelta(milliseconds=100), duration_ms=300.0, status="error", job_id=job_id, chunk_id=5),
        ])
        s.commit()
    return tid


def test_pages_render_for_roles_and_system_is_admin_only(clients, engine):
    jid = create_job(clients)
    for role in ("viewer", "operator", "administrator"):
        c, _ = clients[role]
        assert c.get("/traces").status_code == 200
        assert c.get(f"/jobs/{jid}").status_code == 200
        assert c.get(f"/ui/f/insights/{jid}").status_code == 200
    for role in ("viewer", "operator"):
        c, _ = clients[role]
        assert c.get("/system").status_code == 403 and c.get("/ui/f/system").status_code == 403
    ca, _ = clients["administrator"]
    assert ca.get("/system").status_code == 200
    html = ca.get("/ui/f/system").text
    for needle in ("Кластер координаторов", "Автоматическое обновление агентов", "Квоты", "Каналы уведомлений"):
        assert needle in html
    nav = clients["viewer"][0].get("/traces").text
    assert 'href="/traces"' in nav and 'href="/system"' not in nav
    assert 'href="/system"' in ca.get("/traces").text


def test_insights_fragment_shows_all_extension_blocks(clients, engine):
    jid = create_job(clients)
    html = clients["viewer"][0].get(f"/ui/f/insights/{jid}").text
    for needle in ("Дедупликация по SHA-256", "Репликация в объектное хранилище", "Пропускная способность загрузок",
                   "Автомасштабирование", "Адаптивные блоки", "Очереди проверки и загрузки по серверам", "w1", "w2"):
        assert needle in html
    assert clients["viewer"][0].get("/ui/f/insights/9999").status_code == 404


def test_job_page_has_new_controls(clients):
    jid = create_job(clients)
    html = clients["operator"][0].get(f"/jobs/{jid}").text
    assert "Автоуправление" in html or "Дополнительные показатели" in html and 'name="bandwidth_limit_mbps"' in html and 'name="download_threads::w1"' in html


def test_live_form_applies_download_threads_and_bandwidth(clients, engine):
    jid = create_job(clients)
    r = ui_post(clients["operator"], f"/ui/jobs/{jid}/live",
                {"download_threads": {"w1": 3}, "bandwidth_limit_mbps": 16.5})
    assert r.status_code == 200 and r.json()["ok"]
    with Session(engine) as s:
        link = s.query(m.JobWorker).join(m.Worker).filter(m.Worker.name == "w1").one()
        assert link.download_threads == 3
        assert s.get(m.Job, jid).config["job"]["bandwidth"]["limit_mbps"] == 16.5
        assert s.query(m.Worker).filter_by(name="w1").one().desired["download_threads"] == 3


def test_trace_pages_render_waterfall_without_inline_styles_or_scripts(clients, engine):
    tid = seed_trace(engine, None)
    c, _ = clients["viewer"]
    lst = c.get("/traces").text
    assert tid[:12] in lst and "agent:w1" in lst
    page = c.get(f"/traces/{tid}")
    assert page.status_code == 200
    html = page.text
    assert html.count("<rect") == 3 and "sp-coord" in html and "sp-agent" in html and "sp-err" in html
    assert "POST /api/workers/{worker_id}/lease" in html.replace("&#123;", "{").replace("&#125;", "}") or "lease" in html
    assert not re.search(r"<script(?![^>]*src=)", html) and " style=" not in html                    # совместимо с CSP
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert c.get("/traces/" + "0" * 32).status_code == 404
    assert c.get(f"/api/traces/{tid}").json()["errors"] == 1


def test_rollout_quota_and_channel_actions_via_ui(clients, engine):
    ca = clients["administrator"]
    assert ui_post(ca, "/ui/system/rollout", {"enabled": True}).json()["ok"]
    assert "включена" in ca[0].get("/ui/f/system").text
    assert ui_post(ca, "/ui/system/rollout", {"enabled": False}).json()["ok"]

    with Session(engine) as s:
        uid = s.query(m.User).filter_by(username="operator").one().id
    assert ui_post(ca, f"/ui/system/quota/{uid}", {"max_active_jobs": 2, "max_total_bytes": 10 ** 9}).json()["ok"]
    assert ui_post(ca, "/ui/system/quota/default", {"max_servers_per_job": 4}).json()["ok"]
    api = ca[0].get("/api/users").json()
    op = next(u for u in api if u["username"] == "operator")
    assert op["quota"] == {"max_servers_per_job": 4, "max_active_jobs": 2, "max_total_bytes": 10 ** 9}
    assert ui_post(ca, f"/ui/system/quota/{uid}", {}).json()["ok"]                                   # пустая форма = снять свои значения
    assert ca[0].get("/api/me/quota").json()["quota"] == {"max_servers_per_job": 4}
    assert ui_post(ca, "/ui/system/quota/99999", {}).status_code == 404

    r = ui_post(ca, "/ui/system/channel", {"name": "tg", "kind": "telegram", "min_level": "error",
                                          "config": {"bot_token_ref": "/run/secrets/tg", "chat_id": "7"}})
    assert r.json()["ok"], r.text
    assert "tg" in ca[0].get("/ui/f/system").text
    bad = ui_post(ca, "/ui/system/channel", {"name": "m", "kind": "email", "config": {"smtp_host": "h", "from_addr": "x"}})
    assert bad.status_code == 422 and not bad.json()["ok"]
    mail = ui_post(ca, "/ui/system/channel", {"name": "mail", "kind": "email", "config": {
        "smtp_host": "h", "from_addr": "a@b.c", "to_addrs": "x@y.z, q@w.e"}})
    assert mail.json()["ok"]
    with Session(engine) as s:
        assert s.query(m.NotificationChannel).filter_by(name="mail").one().config["to_addrs"] == ["x@y.z", "q@w.e"]
        cid = s.query(m.NotificationChannel).filter_by(name="tg").one().id
    assert ui_post(ca, "/ui/system/channel", {"name": "tg", "kind": "telegram", "config": {"bot_token_ref": "x", "chat_id": "1"}}).status_code == 409
    t = ui_post(ca, f"/ui/system/channel/{cid}/test")
    assert t.status_code == 502 and "Ошибка отправки" in t.json()["message"]                        # токена нет — понятная ошибка
    assert ui_post(ca, f"/ui/system/channel/{cid}/toggle").json()["ok"]
    assert ui_post(ca, f"/ui/system/channel/{cid}/delete").json()["ok"]
    assert ui_post(ca, f"/ui/system/channel/{cid}/bogus").status_code == 404
    with Session(engine) as s:
        actions = {a.action for a in s.query(m.AuditLog)}
        assert {"quota.set", "quota.default", "rollout.enable", "notify.channel.create", "notify.channel.delete"} <= actions


@pytest.mark.parametrize("path", ["/ui/system/rollout", "/ui/system/quota/default", "/ui/system/channel"])
def test_system_actions_forbidden_for_operator_and_need_csrf(clients, path):
    assert ui_post(clients["operator"], path, {"enabled": True, "name": "x", "kind": "webhook", "config": {}}).status_code == 403
    c, _ = clients["administrator"]
    assert c.post(path, json={"enabled": True}).status_code == 403                                      # без CSRF-заголовка


def test_items_page_shows_dedup_and_replica_columns(clients, engine):
    jid = create_job(clients)
    with Session(engine) as s:
        a = m.Item(job_id=jid, external_id=10, status="completed")
        b = m.Item(job_id=jid, external_id=20, status="completed")
        s.add_all([a, b])
        s.flush()
        da, db_ = m.Download(item_id=a.id, attempt=1, status="completed"), m.Download(item_id=b.id, attempt=1, status="completed")
        s.add_all([da, db_])
        s.flush()
        fa = m.FileRec(download_id=da.id, storage_path="/d/10/video.mp4", size=5, checksum="h", replica_uri="s3://b/10/video.mp4")
        s.add(fa)
        s.flush()
        s.add(m.FileRec(download_id=db_.id, storage_path="/d/20/video.mp4", size=5, checksum="h", dedup_of=fa.id))
        s.commit()
    rows = clients["viewer"][0].get(f"/api/jobs/{jid}/items").json()["items"]
    by = {r["id"]: r for r in rows}
    assert by[10]["replica_uri"] == "s3://b/10/video.mp4" and by[10]["dedup_of_item"] is None
    assert by[20]["dedup_of_item"] == 10
    html = clients["viewer"][0].get(f"/items?job={jid}").text
    assert "s3://b/10/video.mp4" in html and "ID 10" in html
    csvr = clients["viewer"][0].get(f"/api/jobs/{jid}/items", params={"format": "csv"}).text
    assert "dedup_of_item" in csvr.splitlines()[0] and "replica_uri" in csvr.splitlines()[0]
