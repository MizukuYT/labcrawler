from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.services import alerts, leasing
from lc_coordinator.services import workers as wsvc
from tests.integration.conftest import AGENT_HDR

GB = 1024 ** 3


def test_register_is_one_time_and_does_not_leak(lc_app, clients):
    co, ho = clients["operator"]
    from tests.conftest import JOB_YAML
    job = co.post("/api/jobs", json={"config_yaml": JOB_YAML}, headers=ho).json()
    c = TestClient(lc_app, base_url="https://testserver")
    body = {"name": "w1", "enrollment_token": job["enrollment_tokens"]["w1"], "agent_version": "1.0.0"}
    r = c.post("/api/workers/register", json=body, headers=AGENT_HDR)
    assert r.status_code == 200 and r.json()["token"] and r.json()["heartbeat_interval"] == 5
    assert c.post("/api/workers/register", json=body, headers=AGENT_HDR).status_code == 401     # повтор
    bad = {**body, "name": "nope"}
    assert c.post("/api/workers/register", json=bad, headers=AGENT_HDR).status_code == 401      # тот же ответ
    cv, _ = clients["viewer"]
    dump = cv.get("/api/workers").text
    for forbidden in ("token_hash", "enroll_token", r.json()["token"], "ssh_key_ref", "run/secrets"):
        assert forbidden not in dump       # критерий 15: секреты не попадают в ответы API


def test_heartbeat_returns_desired_and_version_bumps(env):
    a = env.agents["w1"]
    r = a.heartbeat(resources={"cpu_percent": 12.5, "disk_free": 100 * GB, "ram_total": 8 * GB, "ram_used": 2 * GB})
    assert r.status_code == 200
    d = r.json()
    assert d["desired"]["threads"] == 2 and d["desired"]["job_state"] == "running"
    v0 = d["config_version"]
    co, ho = env.clients["operator"]
    co.patch(f"/api/jobs/{env.job_id}/live", json={"threads": {"w1": 7}}, headers=ho)
    d2 = a.heartbeat().json()
    assert d2["config_version"] > v0 and d2["desired"]["threads"] == 7
    cv, _ = env.clients["viewer"]
    out = cv.get(f"/api/workers/{a.id}").json()
    assert out["status"] == "online" and out["resources"]["free_disk_gb"] == 100
    assert out["resources"]["ram_pct"] == 25


def test_lease_flow_and_max_two_active_chunks(env):
    a = env.agents["w2"]
    a.heartbeat()
    c1, c2 = a.lease(), a.lease()
    assert c1.status_code == 200 and c2.status_code == 200
    assert (c1.json()["range_start"], c2.json()["range_start"]) == (0, 100)
    assert c1.json()["desired"]["threads"] == 4
    r3 = a.lease()
    assert r3.status_code == 204 and r3.headers["X-Lease-Denied"] == "no_threads"      # без накопления работы
    ok = a.post("complete", {"chunk_id": c1.json()["chunk_id"], "attempt": 1})
    assert ok.status_code == 200 and ok.json()["status"] == "done"
    assert a.lease().status_code == 200


def test_low_disk_stops_leasing_and_logs_once(env, engine):
    a = env.agents["w1"]                                   # min_free_space_gb = 5
    a.heartbeat(resources={"disk_free": 1 * GB})
    for _ in range(3):
        r = a.lease()
        assert r.status_code == 204 and r.headers["X-Lease-Denied"] == "low_disk"     # критерий 9
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="lease.denied", error_code="low_disk").count() == 1
    a.heartbeat(resources={"disk_free": 50 * GB})
    assert a.lease().status_code == 200
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="lease.allowed").count() == 1


def test_overloaded_server_gets_no_blocks(env):
    a = env.agents["w2"]
    a.heartbeat(resources={"cpu_percent": 97})
    assert a.lease().headers["X-Lease-Denied"] == "overloaded"


def test_disk_io_and_network_load_pause_leasing(env):
    """6.3: скорость дисковой подсистемы и занятость сети учитываются при выдаче блоков (пороги задаются настройками)."""
    cfg = env.app.state.settings
    cfg.balancer_disk_io_limit_mbs, cfg.balancer_net_limit_mbps = 100.0, 800.0      # 100 МБ/с; 800 Мбит/с = 100 МБ/с
    a = env.agents["w3"]
    a.heartbeat(resources={"disk_free": 100 * GB, "disk_read_bps": 80e6, "disk_write_bps": 40e6})     # 120 МБ/с > 100
    r = a.lease()
    assert r.status_code == 204 and r.headers["X-Lease-Denied"] == "disk_io"
    a.heartbeat(resources={"disk_free": 100 * GB, "disk_read_bps": 10e6, "disk_write_bps": 10e6,
                           "net_in_bps": 90e6, "net_out_bps": 30e6})                                  # сеть 120 МБ/с > 100
    r = a.lease()
    assert r.status_code == 204 and r.headers["X-Lease-Denied"] == "network"
    a.heartbeat(resources={"disk_free": 100 * GB, "disk_read_bps": 10e6, "disk_write_bps": 10e6,
                           "net_in_bps": 10e6, "net_out_bps": 10e6})
    assert a.lease().status_code == 200
    cfg.balancer_disk_io_limit_mbs = cfg.balancer_net_limit_mbps = None


def test_tokens_are_per_worker(env):
    a, b = env.agents["w1"], env.agents["w2"]
    r = TestClient(env.app, base_url="https://testserver").post(
        f"/api/workers/{b.id}/lease", headers=a.h)
    assert r.status_code == 403


def test_disable_worker(env):
    a = env.agents["w3"]
    co, ho = env.clients["operator"]
    assert co.patch(f"/api/workers/{a.id}", json={"status": "disabled"}, headers=ho).json()["status"] == "disabled"
    assert "disabled" in a.heartbeat().json()["commands"]
    assert a.lease().status_code == 204
    co.patch(f"/api/workers/{a.id}", json={"status": "enabled"}, headers=ho)
    a.heartbeat()
    assert a.lease().status_code == 200
    cv, hv = env.clients["viewer"]
    assert cv.patch(f"/api/workers/{a.id}", json={"threads": 3}, headers=hv).status_code == 403


def test_immediate_stop_sends_cancel_command(env):
    a = env.agents["w1"]
    a.heartbeat(resources={"disk_free": 50 * GB})
    ch = a.lease().json()
    assert a.heartbeat().json()["commands"] == []
    assert env.op("stop").json()["state"] == "stopping"
    assert "cancel" in a.heartbeat().json()["commands"]
    r = a.post("fail", {"chunk_id": ch["chunk_id"], "attempt": ch["attempt"], "error_code": "cancelled", "next_id": 12})
    assert r.status_code == 200
    cv, _ = env.clients["viewer"]
    assert cv.get(f"/api/jobs/{env.job_id}").json()["state"] == "stopped"


def test_drop_chunk_command_when_lease_was_lost(env, engine):
    a, b = env.agents["w1"], env.agents["w2"]
    a.heartbeat(resources={"disk_free": 50 * GB})
    ch = a.lease().json()
    with Session(engine) as s:
        later = leasing.db_now(s) + timedelta(seconds=31)
        leasing.lease(s, __import__("uuid").UUID(b.id), now=later)
        s.commit()
    hb = a.heartbeat(current_chunk_id=ch["chunk_id"]).json()
    assert f"drop_chunk:{ch['chunk_id']}" in hb["commands"]


def test_heartbeat_loss_alert_dedup_and_resolve(env, engine):
    a = env.agents["w1"]
    a.heartbeat()
    with Session(engine) as s:
        w = s.get(m.Worker, __import__("uuid").UUID(a.id))
        w.last_heartbeat_at = wsvc.db_now(s) - timedelta(seconds=31)
        s.commit()
        assert alerts.evaluate(s) >= 1
        assert alerts.evaluate(s) == 0                      # второй раз не дублируется
        assert wsvc.mark_offline(s) == 1
        s.commit()
        assert [e.error_code for e in alerts.open_alerts(s) if e.worker_id == w.id] == ["heartbeat_lost"]
    a.heartbeat()                                           # вернулся
    with Session(engine) as s:
        alerts.evaluate(s)
        s.commit()
        assert not [e for e in alerts.open_alerts(s) if e.error_code == "heartbeat_lost"]
        assert s.get(m.Worker, __import__("uuid").UUID(a.id)).status == "online"


def test_alerts_low_disk_429_version_and_cpu(env, engine):
    a = env.agents["w1"]
    a.post("heartbeat", {"agent_version": "0.9.0", "resources": {"disk_free": 1 * GB, "cpu_percent": 95},
                         "metrics": {"window_requests": 50, "window_errors": 40, "window_429": 30}})
    with Session(engine) as s:
        alerts.evaluate(s)
        s.commit()
        codes = {e.error_code for e in alerts.open_alerts(s)}
    assert {"low_disk", "high_cpu_ram", "error_rate", "many_429", "agent_version_mismatch"} <= codes


def test_metrics_endpoint_and_ip_change(env, engine):
    a = env.agents["w2"]
    a.heartbeat(resources={"cpu_percent": 33.0, "net_in_bps": 1000}, metrics={"ids_per_s": 42.5, "http_status": {"200": 5}},
                addr="10.9.9.1")
    a.heartbeat(addr="10.9.9.2")
    cv, _ = env.clients["viewer"]
    rows = cv.get(f"/api/workers/{a.id}/metrics").json()
    assert len(rows) == 2 and rows[0]["cpu_percent"] == 33.0 and rows[0]["ids_per_s"] == 42.5
    assert rows[0]["http_status"] == {"200": 5}
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="worker.addr_changed").count() == 2   # регистрация -> .1 -> .2
    assert cv.get(f"/api/workers/{a.id}").json()["last_addr"] == "10.9.9.2"      # изменение IP не ломает токен


def test_api_version_header_enforced(env):
    a = env.agents["w1"]
    r = TestClient(env.app, base_url="https://testserver").post(
        f"/api/workers/{a.id}/heartbeat", headers={**a.h, "X-Agent-Api": "2"},
        json={"agent_version": "1.0.0"})
    assert r.status_code == 426
