import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import db, models as m
from lc_coordinator.app import create_app
from lc_coordinator.security import (
    Role, Settings, create_user, issue_enrollment_token, register_agent, require_role, require_worker,
    rotate_agent_token, rotate_enrollment_token, sha256_hex,
)


@pytest.fixture()
def app(engine, pg_url):
    db.init_db(pg_url)
    app = create_app(Settings(session_secret="test-secret", secure_cookies=True))

    @app.post("/t/operator")
    def t_op(u=Depends(require_role(Role.operator))):
        return {"ok": True}

    @app.get("/t/viewer")
    def t_view(u=Depends(require_role(Role.viewer))):
        return {"ok": True}

    @app.get("/t/ssh")
    def t_ssh(u=Depends(require_role(Role.administrator))):
        return {"ok": True}

    @app.post("/t/w/{worker_id}")
    def t_w(worker_id: uuid.UUID, w=Depends(require_worker)):
        return {"id": str(w.id)}

    with Session(engine) as s:
        create_user(s, "v", "pw-viewer-123", Role.viewer)
        create_user(s, "o", "pw-operator-123", Role.operator)
        create_user(s, "a", "pw-admin-123", Role.administrator)
        s.commit()
    return app


def login(app, user, pw):
    c = TestClient(app, base_url="https://testserver")
    r = c.post("/api/auth/login", json={"username": user, "password": pw})
    return c, r


def test_login_and_roles(app):
    cv, r = login(app, "v", "pw-viewer-123")
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    hdr = {"X-CSRF-Token": r.json()["csrf_token"]}
    assert cv.get("/t/viewer").status_code == 200
    assert cv.post("/t/operator", headers=hdr).status_code == 403   # viewer не может изменять
    assert cv.get("/t/ssh").status_code == 403

    co, r = login(app, "o", "pw-operator-123")
    hdr = {"X-CSRF-Token": r.json()["csrf_token"]}
    assert co.post("/t/operator", headers=hdr).status_code == 200
    assert co.get("/t/ssh").status_code == 403                       # operator не пускается в SSH

    ca, r = login(app, "a", "pw-admin-123")
    assert ca.get("/t/ssh").status_code == 200


def test_unauthenticated_is_401(app):
    c = TestClient(app, base_url="https://testserver")
    assert c.get("/t/viewer").status_code == 401


def test_csrf_required_for_unsafe_methods(app):
    co, r = login(app, "o", "pw-operator-123")
    assert co.post("/t/operator").status_code == 403                                  # без токена
    assert co.post("/t/operator", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert co.post("/t/operator", headers={"X-CSRF-Token": r.json()["csrf_token"]}).status_code == 200


def test_cookie_flags(app):
    _, r = login(app, "v", "pw-viewer-123")
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "secure" in sc and "samesite=strict" in sc


def test_bad_password_and_rate_limit(app):
    c = TestClient(app, base_url="https://testserver")
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "v", "password": "bad"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "v", "password": "pw-viewer-123"})
    assert r.status_code == 429  # шестая попытка заблокирована, даже с верным паролем
    assert "retry-after" in r.headers


def test_login_events_are_audited(app, engine):
    login(app, "v", "pw-viewer-123")
    login(app, "v", "bad")
    with Session(engine) as s:
        actions = {a.action for a in s.query(m.AuditLog)}
    assert {"login", "login_failed"} <= actions


def test_tampered_cookie_rejected(app):
    c, r = login(app, "a", "pw-admin-123")
    good = c.cookies.get("lc_session")
    fresh = TestClient(app, base_url="https://testserver")
    assert fresh.get("/t/viewer", headers={"Cookie": "lc_session=garbage"}).status_code == 401
    assert fresh.get("/t/viewer", headers={"Cookie": f"lc_session={good}x"}).status_code == 401
    assert fresh.get("/t/viewer", headers={"Cookie": f"lc_session={good}"}).status_code == 200


def mkworker(s, name="w1"):
    w = m.Worker(name=name, host="h", storage_path="/d")
    s.add(w)
    s.flush()
    return w


def test_agent_token_lifecycle(app, engine):
    with Session(engine) as s:
        w = mkworker(s)
        enroll = issue_enrollment_token(s, w)
        assert w.enroll_token_hash == sha256_hex(enroll)       # хранится только хэш
        token = register_agent(s, w, enroll)
        s.commit()
        wid = w.id
    c = TestClient(app)
    ok = c.post(f"/t/w/{wid}", headers={"Authorization": f"Bearer {token}", "X-Agent-Api": "1"})
    assert ok.status_code == 200

    # повторная регистрация по тому же enrollment-токену невозможна
    with Session(engine) as s:
        w = s.get(m.Worker, wid)
        with pytest.raises(Exception) as ei:
            register_agent(s, w, enroll)
        assert getattr(ei.value, "status_code", None) == 401

    # ротация: старый токен перестаёт работать
    with Session(engine) as s:
        w = s.get(m.Worker, wid)
        new = rotate_agent_token(s, w)
        s.commit()
    assert c.post(f"/t/w/{wid}", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert c.post(f"/t/w/{wid}", headers={"Authorization": f"Bearer {new}"}).status_code == 200


def test_token_of_a_cannot_access_b(app, engine):
    with Session(engine) as s:
        a, b = mkworker(s, "a"), mkworker(s, "b")
        ta = register_agent(s, a, issue_enrollment_token(s, a))
        s.commit()
        bid = b.id
    r = TestClient(app).post(f"/t/w/{bid}", headers={"Authorization": f"Bearer {ta}"})
    assert r.status_code == 403


def test_agent_api_version_check(app, engine):
    with Session(engine) as s:
        w = mkworker(s)
        t = register_agent(s, w, issue_enrollment_token(s, w))
        s.commit()
        wid = w.id
    c = TestClient(app)
    h = {"Authorization": f"Bearer {t}"}
    assert c.post(f"/t/w/{wid}", headers={**h, "X-Agent-Api": "2"}).status_code == 426
    assert c.post(f"/t/w/{wid}", headers={**h, "X-Agent-Api": "1.4"}).status_code == 200  # минорные совместимы
    assert c.post(f"/t/w/{wid}").status_code == 401


def test_rotate_enrollment_token_invalidates_old(app, engine):
    with Session(engine) as s:
        w = mkworker(s)
        old = issue_enrollment_token(s, w)
        rotate_enrollment_token(s, w)
        with pytest.raises(Exception) as ei:
            register_agent(s, w, old)
        assert getattr(ei.value, "status_code", None) == 401
