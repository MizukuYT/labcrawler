"""Режим высокой доступности координатора (раздел 24, п. 10)."""
import asyncio
import gc

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from lc_coordinator import db, models as m
from lc_coordinator.app import create_app
from lc_coordinator.security import Role, Settings, create_user
from lc_coordinator.services import leasing
from lc_coordinator.services.ha import Cluster, list_nodes
from lc_coordinator.services.loops import Background
from tests.conftest import JOB_YAML, _free_port
from tests.integration.conftest import AGENT_HDR, LiveCoord, wait_for


@pytest.fixture()
def dbinit(engine, pg_url):
    db.init_db(pg_url)
    yield pg_url
    gc.collect()               # потерянные объекты Cluster снимают свои блокировки


@pytest.fixture(autouse=True)
def _release_locks():
    yield
    gc.collect()


def test_exactly_one_leader_among_three_nodes(dbinit):
    nodes = [Cluster(f"n{i}") for i in range(3)]
    assert [n.tick() for n in nodes] == [True, False, False]
    assert [n.tick() for n in nodes] == [True, False, False]                  # лидерство удерживается
    with Session(db.get_engine()) as s:
        info = {n["node_id"]: n for n in list_nodes(s)}
    assert set(info) == {"n0", "n1", "n2"} and [info[k]["is_leader"] for k in sorted(info)] == [True, False, False]
    assert all(n["alive"] for n in info.values())


def test_graceful_resign_hands_over_immediately(dbinit):
    a, b = Cluster("a"), Cluster("b")
    assert a.tick() and not b.tick()
    a.resign()
    assert a.is_leader is False and b.tick() is True
    with Session(db.get_engine()) as s:
        assert {n["node_id"] for n in list_nodes(s)} == {"b"}                   # ушедший узел удалён из списка


def test_leader_crash_releases_lock_and_follower_takes_over(dbinit):
    a, b = Cluster("a"), Cluster("b")
    assert a.tick() and not b.tick()
    a._conn.invalidate()                                                       # «падение процесса»: соединение пропало
    assert b.tick() is True                                                    # другой узел получил блокировку
    assert a.tick() is False                                                   # бывший лидер это обнаружил и не работает как лидер
    with Session(db.get_engine()) as s:
        nodes = {n["node_id"]: n for n in list_nodes(s)}
    assert nodes["b"]["is_leader"] and not nodes["a"]["is_leader"]


def test_resigned_node_never_returns_to_leadership(dbinit):
    """Запоздавший тик остановленного узла не должен снова захватить блокировку (иначе новому экземпляру нечем руководить)."""
    a, b = Cluster("a"), Cluster("b")
    assert a.tick()
    a.resign()
    for _ in range(3):
        assert a.tick() is False and a.is_leader is False                         # остановленный узел больше не участвует
    assert b.tick() is True
    with Session(db.get_engine()) as s:
        assert {n["node_id"] for n in list_nodes(s)} == {"b"}                     # и не «воскресает» в списке узлов


def test_follower_does_not_become_leader_while_leader_lives(dbinit):
    a, b = Cluster("a"), Cluster("b")
    a.tick()
    for _ in range(5):
        assert b.tick() is False
        assert a.tick() is True
    assert b.transitions == 0 and a.transitions == 1


def test_lost_database_connection_demotes_leader(dbinit):
    a = Cluster("a")
    assert a.tick()
    a._conn.invalidate()
    b = Cluster("b")
    assert b.tick() is True                                                    # пока a не заметил — лидер уже b
    assert a.tick() is False


async def test_background_runs_leader_only_tasks_only_on_leader():
    calls = {"leader": 0, "follower": 0, "always": 0}

    class Fake:
        def __init__(self, leader):
            self.is_leader = leader

    for name, leader in (("leader", True), ("follower", False)):
        bg = Background(cluster=Fake(leader))
        t1 = asyncio.create_task(bg._loop("x", 0.01, lambda n=name: calls.__setitem__(n, calls[n] + 1)))
        t2 = asyncio.create_task(bg._loop("y", 0.01, lambda: calls.__setitem__("always", calls["always"] + 1), leader_only=False))
        await asyncio.sleep(0.2)
        t1.cancel()
        t2.cancel()
    assert calls["leader"] > 3 and calls["follower"] == 0 and calls["always"] > 6


def make_instance(pg_url, name, **kw):
    return create_app(Settings(session_secret="shared-secret", secure_cookies=True, node_id=name, balancer_ram_limit=100.0),
                      background=False, **kw)


def test_api_is_stateless_across_instances(engine, pg_url):
    """Сессия, выданная одним экземпляром, действует на другом; блок, взятый на одном, подтверждается на другом."""
    db.init_db(pg_url)
    app_a, app_b = make_instance(pg_url, "a"), make_instance(pg_url, "b")
    with Session(engine) as s:
        create_user(s, "op", "pw-operator-123", Role.operator)
        s.commit()
    ca = TestClient(app_a, base_url="https://testserver")
    login = ca.post("/api/auth/login", json={"username": "op", "password": "pw-operator-123"})
    csrf = login.json()["csrf_token"]
    cb = TestClient(app_b, base_url="https://testserver", cookies=dict(ca.cookies))
    assert cb.get("/api/jobs").status_code == 200                              # вход выполнен на A, запрос обслужен B
    job = cb.post("/api/jobs", json={"name": "ha", "config_yaml": JOB_YAML}, headers={"X-CSRF-Token": csrf}).json()
    ca.post(f"/api/jobs/{job['id']}/start", headers={"X-CSRF-Token": csrf})
    tok = job["enrollment_tokens"]["w1"]
    reg = TestClient(app_a, base_url="https://testserver").post("/api/workers/register", headers=AGENT_HDR, json={
        "name": "w1", "enrollment_token": tok, "agent_version": "1.0.0"}).json()
    h = {**AGENT_HDR, "Authorization": f"Bearer {reg['token']}"}
    lease = TestClient(app_a, base_url="https://testserver").post(f"/api/workers/{reg['worker_id']}/lease", headers=h)
    assert lease.status_code == 200
    ch = lease.json()
    done = TestClient(app_b, base_url="https://testserver").post(
        f"/api/workers/{reg['worker_id']}/complete", headers=h, json={"chunk_id": ch["chunk_id"], "attempt": ch["attempt"]})
    assert done.status_code == 200 and done.json()["status"] == "done"
    assert app_a.state.node_id == "a" and app_b.state.node_id == "b"


def test_health_reports_node_and_cluster_endpoint_lists_members(engine, pg_url):
    db.init_db(pg_url)
    app = make_instance(pg_url, "node-x")
    c = TestClient(app, base_url="https://testserver")
    h = c.get("/api/health").json()
    assert h["node"] == "node-x" and h["leader"] is False
    with Session(engine) as s:
        create_user(s, "v", "pw-viewer-123", Role.viewer)
        s.commit()
    c.post("/api/auth/login", json={"username": "v", "password": "pw-viewer-123"})
    app.state.cluster = Cluster("node-x")
    app.state.cluster.tick()
    r = c.get("/api/cluster").json()
    assert r["self"] == "node-x" and r["is_leader"] is True and [n["node_id"] for n in r["nodes"]] == ["node-x"]


# ------------------------------------------------------------------ два живых координатора

def start_live(pg_url, name):
    lc = LiveCoord(_free_port(), settings_kw={"node_id": name, "session_secret": "shared-secret"},
                   app_kw={"cluster_s": 0.3, "control_s": 0.5})
    lc.start(fast_s=0.3, alerts_s=1.0)
    return lc


async def test_two_live_coordinators_failover_of_background_work(engine, pg_url, lc_app):
    """Лидер падает — второй экземпляр становится лидером и возвращает просроченные аренды (иначе блок завис бы)."""
    a = start_live(pg_url, "A")
    await wait_for(lambda: a.app.state.cluster.is_leader, timeout=10, what="A лидер")
    b = start_live(pg_url, "B")
    await asyncio.sleep(1.0)
    assert not b.app.state.cluster.is_leader                                    # лидер один
    assert httpx.get(f"{a}/api/health").json()["leader"] is True and httpx.get(f"{b}/api/health").json()["leader"] is False

    # просроченная аренда у «исчезнувшего» агента: пока живой лидер, A сам её вернёт — поэтому создаём после его остановки
    with Session(engine) as s:
        from lc_coordinator.config import JobConfig
        from lc_coordinator.services import jobs as jobsvc

        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(JOB_YAML), user=None, name="ha")
        jobsvc.start(s, job.id)
        w = s.query(m.Worker).filter_by(name="w1").one()
        job_id, worker_id = job.id, w.id
        s.commit()
    a.stop()                                                                    # лидер остановлен
    with Session(engine) as s:
        ch = m.RangeChunk(job_id=job_id, range_start=0, range_end=9, next_id=0, status="leased", leased_by=worker_id,
                          attempt=1, lease_expires_at=s.execute(text("select now() - interval '60 seconds'")).scalar())
        s.add(ch)
        s.commit()
        cid = ch.id
    await wait_for(lambda: b.app.state.cluster.is_leader, timeout=15, what="B стал лидером")
    await wait_for(lambda: _status(engine, cid) == "queued", timeout=20, what="лидер B вернул просроченную аренду в очередь")
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="lease.reaped", chunk_id=cid).count() == 1
    b.stop()


def _status(engine, cid):
    with Session(engine) as s:
        return s.get(m.RangeChunk, cid).status
