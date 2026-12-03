"""Юнит-тесты кнопки удаления агента и безопасной очистки предупреждений (работают и без PostgreSQL)."""
from __future__ import annotations

import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
import base64
import json
import uuid

from fastapi import Request
from markupsafe import Markup

from lc_coordinator.security import Role
from lc_coordinator.services import alerts as alertsvc
from lc_coordinator.web import views


def _fake_request(path: str = "/workers") -> Request:
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(session_secret="unit-test-secret"),
        sessions=SimpleNamespace(read=lambda _: {"csrf": "unit-csrf"}),
    ))
    scope = {
        "type": "http", "method": "GET", "path": path, "query_string": b"",
        "headers": [(b"host", b"testserver")], "app": app, "scheme": "https", "server": ("testserver", 443),
    }
    return Request(scope)


def _worker_vm(wid: str, *, status: str = "offline", name: str = "worker-5", host: str = "192.168.0.91") -> dict:
    return {
        "id": wid, "name": name, "host": host, "addr": host, "hostname": None, "status": status,
        "agent_version": None, "heartbeat_age": None, "chunks": [], "threads": 8,
        "active_checks": 0, "active_downloads": 0, "downloads": [],
        "cpu": None, "load1": None, "ram_total": None, "ram_used": None, "ram_pct": None,
        "swap_used": None, "disk_total": None, "disk_free": None, "net_in": None, "net_out": None,
        "disk_read": None, "disk_write": None, "open_files": None, "connections": None,
        "errors": 0, "retries": 0, "uptime": None, "ids_per_s": 0.0, "download_bps": 0.0,
        "lease_denied": None, "min_free_gb": 5.0, "http_status": {},
        "download_queue": None, "download_threads": None, "check_queue": None, "build_id": None, "forecast": None,
    }


def _render_card(w: dict, role: Role, open_ids: set[str] | None = None) -> str:
    req = _fake_request("/workers")
    user = SimpleNamespace(username="u", role=role)
    return views.templates.get_template("f_workers_one.html").render({
        "request": req, "user": user, "csrf": "csrf-tok", "Role": Role, "now": None,
        "w": w, "expand": False, "toggle": True, "open_ids": open_ids or set(), "open_all": False,
    })


def test_delete_button_rendered_only_for_admin_with_signed_confirm_and_no_js():
    wid = str(uuid.uuid4())
    for st in ("online", "offline", "registered"):
        admin_html = _render_card(_worker_vm(wid, status=st), Role.administrator)
        assert f'action="/ui/workers/{wid}/delete"' not in admin_html           # удаление — через отдельную подписанную страницу /confirm
        assert "<script" not in admin_html.lower() and "onclick=" not in admin_html.lower()
        assert "<details" not in admin_html.lower() and 'style="' not in admin_html.lower()
        m_link = re.search(r'<a class="btn danger" href="(/confirm\?[^"]+)"[^>]*>Удалить</a>', admin_html)
        assert m_link is not None
        qs = parse_qs(urlparse(m_link.group(1).replace("&amp;", "&")).query)
        payload = json.loads(base64.urlsafe_b64decode(qs["p"][0] + "=" * (-len(qs["p"][0]) % 4)).decode())
        assert payload["a"] == f"/ui/workers/{wid}/delete"
        assert payload["y"] == "Да, удалить"
        assert "worker-5" in payload["t"] and "192.168.0.91" in payload["t"]

    for role in (Role.viewer, Role.operator):
        html = _render_card(_worker_vm(wid, status="offline"), role)
        assert "Удалить" not in html and "/confirm" not in html and "/delete" not in html


def test_delete_button_escapes_untrusted_worker_name_and_host():
    wid = str(uuid.uuid4())
    xss = "<script>alert(1)</script>"
    html = _render_card(_worker_vm(wid, name=xss, host=xss), Role.administrator)
    assert xss not in html and "&lt;script&gt;" in html

    # проверяем саму страницу /confirm (шаблон worker.html + f_worker.html -> confirm_page)
    req_one = _fake_request(f"/workers/{wid}")
    detail_html = views.templates.get_template("worker.html").render({
        "request": req_one, "user": SimpleNamespace(username="a", role=Role.administrator), "csrf": "t",
        "Role": Role, "now": None, "w": SimpleNamespace(id=wid, name=xss), "page": "workers",
        "live_link": None,
        "frag": Markup(views.templates.get_template("f_worker.html").render({
            "request": req_one, "user": SimpleNamespace(username="a", role=Role.administrator), "csrf": "t",
            "Role": Role, "now": None, "v": _worker_vm(wid, name=xss, host=xss),
            "hist": {"cpu": {"points": "", "max": 0}, "ids": {"points": "", "max": 0},
                     "dl": {"points": "", "max": 0}, "net": {"points": "", "max": 0}, "samples": 0},
        })),
    })
    m_link = re.search(r'<a class="btn danger" href="(/confirm\?[^"]+)"[^>]*>Удалить</a>', detail_html)
    assert m_link is not None
    qs = parse_qs(urlparse(m_link.group(1).replace("&amp;", "&")).query)
    resp = views.confirm_page(req_one, p=qs["p"][0], s=qs["s"][0], user=SimpleNamespace(username="a", role=Role.administrator))
    body = resp.body.decode("utf-8")
    assert resp.status_code == 200 and xss not in body and "&lt;script&gt;" in body
    assert f'action="/ui/workers/{wid}/delete"' in body and f'name="_back" value="/workers/{wid}"' in body
    assert "http-equiv" not in body and "Да, удалить" in body


def test_resolve_worker_closes_worker_alerts_without_touching_job_alerts(monkeypatch):
    wid = uuid.uuid4()
    other_wid = uuid.uuid4()
    opened = [
        SimpleNamespace(worker_id=wid, job_id=None, error_code="heartbeat_lost",
                        message="5: нет heartbeat", data={"key": "heartbeat_lost:5", "subject": "5"}),
        SimpleNamespace(worker_id=None, job_id=None, error_code="worker_unreachable",
                        message="5: недоступен", data={"key": "worker_unreachable:5", "subject": "5"}),
        SimpleNamespace(worker_id=None, job_id=5, error_code="job_stalled",
                        message="задание 5 не продвигается", data={"key": "job_stalled:5", "subject": "5"}),
        SimpleNamespace(worker_id=other_wid, job_id=None, error_code="low_disk",
                        message="w2: мало места", data={"key": "low_disk:w2", "subject": "w2"}),
    ]
    resolved: list[dict] = []
    monkeypatch.setattr(alertsvc, "open_alerts", lambda s: opened)
    monkeypatch.setattr(alertsvc, "emit_event", lambda s, **kw: resolved.append(kw))

    closed = alertsvc.resolve_worker(None, wid, "5")
    assert closed == 2
    assert [r["error_code"] for r in resolved] == ["heartbeat_lost", "worker_unreachable"]
    assert all(r["op"] == "alert.resolve" for r in resolved)
