"""Подписанные служебные сообщения между координатором и агентами (раздел 24, п. 13)."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_agent.client import AuthError, BadSignature, CoordinatorClient
from lc_common import signing as sg
from lc_common.schemas import HeartbeatReq, RegisterReq
from lc_coordinator import models as m
from tests.conftest import JOB_YAML

HDR = {"X-Agent-Api": "1"}


def make_app(engine, pg_url, **settings):
    from lc_coordinator import db
    from lc_coordinator.app import create_app
    from lc_coordinator.security import Settings

    db.init_db(pg_url)
    return create_app(Settings(session_secret="test-secret", secure_cookies=True, balancer_ram_limit=100.0, **settings))


def enroll(app, engine, name="w1"):
    """Создать задание, зарегистрировать агента; вернуть (TestClient, worker_id, token, key)."""
    from lc_coordinator.security import Role, create_user

    with Session(engine) as s:
        create_user(s, "op", "pw-operator-123", Role.operator)
        s.commit()
    op = TestClient(app, base_url="https://testserver")
    r = op.post("/api/auth/login", json={"username": "op", "password": "pw-operator-123"})
    h = {"X-CSRF-Token": r.json()["csrf_token"]}
    job = op.post("/api/jobs", json={"name": "t", "config_yaml": JOB_YAML}, headers=h).json()
    c = TestClient(app, base_url="https://testserver")
    reg = c.post("/api/workers/register", headers=HDR, json={
        "name": name, "enrollment_token": job["enrollment_tokens"][name], "agent_version": "1.0.0"}).json()
    return c, reg["worker_id"], reg["token"], bytes.fromhex(reg["signing_key"]) if reg.get("signing_key") else None, op, h


def signed_post(c, key, wid, token, tail, body, **kw):
    raw = json.dumps(body, separators=(",", ":")).encode()
    path = f"/api/workers/{wid}/{tail}"
    h = {**HDR, "Authorization": f"Bearer {token}", "Content-Type": "application/json",
         **sg.sign_request(key, "POST", path, raw, **kw)}
    return c.post(path, content=raw, headers=h), h, raw


HB = {"agent_version": "1.0.0", "resources": {}, "metrics": {}}


def test_registration_returns_key_that_matches_server_derivation(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, *_ = enroll(app, engine)
    assert key is not None and len(key) == 32
    from lc_coordinator.security import worker_signing_key

    with Session(engine) as s:
        assert worker_signing_key(app.state.settings, s.get(m.Worker, wid)) == key


def test_required_mode_rejects_unsigned_and_accepts_signed_with_signed_response(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, *_ = enroll(app, engine)
    r = c.post(f"/api/workers/{wid}/heartbeat", json=HB, headers={**HDR, "Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and "подпись" in r.json()["detail"]
    with Session(engine) as s:
        ev = s.query(m.Event).filter_by(op="agent.signature_rejected").one()
        assert ev.error_code == "signature_missing"
    r, h, _ = signed_post(c, key, wid, token, "heartbeat", HB)
    assert r.status_code == 200
    sg.verify_response(key, r.status_code, r.headers, h[sg.H_NONCE], r.content)         # ответ подписан и привязан к запросу


def test_replayed_and_tampered_requests_are_rejected(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, *_ = enroll(app, engine)
    r, h, raw = signed_post(c, key, wid, token, "heartbeat", HB)
    assert r.status_code == 200
    again = c.post(f"/api/workers/{wid}/heartbeat", content=raw, headers=h)               # то же сообщение второй раз
    assert again.status_code == 401 and "replay" in again.json()["detail"]
    r2, h2, _ = signed_post(c, key, wid, token, "heartbeat", HB)
    tampered = c.post(f"/api/workers/{wid}/heartbeat", content=raw.replace(b"1.0.0", b"6.6.6"), headers=h2)
    assert tampered.status_code == 401 and "bad_signature" in tampered.json()["detail"]
    r3, h3, _ = signed_post(c, key, wid, token, "heartbeat", HB, now=1_000_000)             # давнее время
    assert r3.status_code == 401 and "stale" in r3.json()["detail"]


def test_other_workers_key_is_useless(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, *_ = enroll(app, engine)
    other = sg.derive_key(b"attacker", wid, "x")
    r, *_ = signed_post(c, other, wid, token, "heartbeat", HB)
    assert r.status_code == 401


def test_optional_mode_accepts_unsigned_but_validates_present_signature(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="optional")
    c, wid, token, key, *_ = enroll(app, engine)
    assert c.post(f"/api/workers/{wid}/heartbeat", json=HB, headers={**HDR, "Authorization": f"Bearer {token}"}).status_code == 200
    bad = {**HDR, "Authorization": f"Bearer {token}", **sg.sign_request(b"x" * 32, "POST", f"/api/workers/{wid}/heartbeat", b"{}")}
    assert c.post(f"/api/workers/{wid}/heartbeat", json=HB, headers=bad).status_code == 401


def test_token_rotation_invalidates_old_key(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, op, h = enroll(app, engine)
    from lc_coordinator.security import Role, create_user

    with Session(engine) as s:
        create_user(s, "adm", "pw-admin-123", Role.administrator)
        s.commit()
    adm = TestClient(app, base_url="https://testserver")
    csrf = adm.post("/api/auth/login", json={"username": "adm", "password": "pw-admin-123"}).json()["csrf_token"]
    new_enroll = adm.post(f"/api/workers/{wid}/rotate-token", headers={"X-CSRF-Token": csrf}).json()["enrollment_token"]
    r, *_ = signed_post(c, key, wid, token, "heartbeat", HB)
    assert r.status_code == 401                                                              # старый токен и ключ отозваны
    reg = c.post("/api/workers/register", headers=HDR, json={"name": "w1", "enrollment_token": new_enroll,
                                                            "agent_version": "1.0.0"}).json()
    new_key = bytes.fromhex(reg["signing_key"])
    assert new_key != key
    r, *_ = signed_post(c, new_key, wid, reg["token"], "heartbeat", HB)
    assert r.status_code == 200


def test_signing_key_never_appears_in_api_output(engine, pg_url):
    app = make_app(engine, pg_url, signing_mode="required")
    c, wid, token, key, op, h = enroll(app, engine)
    from lc_coordinator.security import Role, create_user

    with Session(engine) as s:
        create_user(s, "v", "pw-viewer-123", Role.viewer)
        s.commit()
    v = TestClient(app, base_url="https://testserver")
    v.post("/api/auth/login", json={"username": "v", "password": "pw-viewer-123"})
    for path in ("/api/workers", f"/api/workers/{wid}", "/api/jobs/1/events"):
        body = v.get(path).text
        assert key.hex() not in body and token not in body


# ------------------------------------------------------------------ клиент агента

def handler_factory(key, tamper=None, unsigned=False):
    """Фальшивый координатор: отвечает на heartbeat подписанным (или испорченным) ответом."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.dumps({"config_version": 1, "desired": {}, "commands": [], "heartbeat_interval": 5},
                          separators=(",", ":")).encode()
        h = {"content-type": "application/json"}
        if not unsigned:
            h.update(sg.sign_response(key, 200, request.headers[sg.H_NONCE], body))
        if tamper:
            body = tamper(body)
        return httpx.Response(200, content=body, headers=h)
    return handler


def client_with(handler, key):
    return CoordinatorClient("https://coord", token="t", worker_id="w", signing_key=key,
                             http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_wait=0)


KEY = sg.derive_key(b"m", "w", "h")


async def test_client_accepts_correctly_signed_response():
    c = client_with(handler_factory(KEY), KEY)
    resp = await c.heartbeat(HeartbeatReq(agent_version="1"))
    assert resp.config_version == 1


async def test_client_rejects_tampered_unsigned_and_foreign_responses():
    cmd = lambda b: b.replace(b'"commands":[]', b'"commands":["cancel"]')            # noqa: E731
    with pytest.raises(BadSignature):
        await client_with(handler_factory(KEY, tamper=cmd), KEY).heartbeat(HeartbeatReq(agent_version="1"))
    with pytest.raises(BadSignature):
        await client_with(handler_factory(KEY, unsigned=True), KEY).heartbeat(HeartbeatReq(agent_version="1"))
    with pytest.raises(BadSignature):
        await client_with(handler_factory(sg.derive_key(b"evil", "w", "h")), KEY).heartbeat(HeartbeatReq(agent_version="1"))


async def test_client_sends_signature_headers_on_every_attempt():
    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        if len(seen) == 1:
            return httpx.Response(503)
        return handler_factory(KEY)(request)

    async def nosleep(_):
        return None

    c = CoordinatorClient("https://coord", token="t", worker_id="w", signing_key=KEY, sleep=nosleep, max_wait=30,
                          http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await c._call("POST", "/api/workers/w/heartbeat", {"agent_version": "1"})
    assert len(seen) == 2 and seen[0][sg.H_NONCE.lower()] != seen[1][sg.H_NONCE.lower()]                  # новая подпись на повтор
    assert all(sg.H_SIG.lower() in h for h in seen)


async def test_client_without_key_does_not_sign():
    seen = []

    def handler(request):
        seen.append(request.headers)
        return httpx.Response(200, json={"config_version": 0, "desired": {}, "commands": [], "heartbeat_interval": 5})

    c = CoordinatorClient("https://coord", token="t", worker_id="w", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await c.heartbeat(HeartbeatReq(agent_version="1"))
    assert sg.H_SIG.lower() not in seen[0]


async def test_auth_errors_are_raised_before_signature_checks():
    c = client_with(lambda r: httpx.Response(401, json={"detail": "x"}), KEY)
    with pytest.raises(AuthError):
        await c.heartbeat(HeartbeatReq(agent_version="1"))
