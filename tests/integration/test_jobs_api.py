import csv
import io
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from lc_coordinator import models as m
from tests.conftest import JOB_YAML


def create(clients, yaml=JOB_YAML):
    c, h = clients["operator"]
    r = c.post("/api/jobs", json={"name": "t", "config_yaml": yaml}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def op(clients, job_id, name, **kw):
    c, h = clients["operator"]
    return c.post(f"/api/jobs/{job_id}/{name}", headers=h, **kw)


def test_create_returns_created_state_and_one_time_tokens(clients):
    j = create(clients)
    assert j["state"] == "created"
    assert j["range"] == {"from": 0, "to": 99}
    assert set(j["enrollment_tokens"]) == {"w1", "w2"}
    c, _ = clients["viewer"]
    assert "enrollment_tokens" not in c.get(f"/api/jobs/{j['id']}").json()


def test_roles_on_create(clients, lc_app):
    c, h = clients["viewer"]
    assert c.post("/api/jobs", json={"config_yaml": JOB_YAML}, headers=h).status_code == 403
    from fastapi.testclient import TestClient
    assert TestClient(lc_app, base_url="https://testserver").post("/api/jobs", json={}).status_code == 401


def test_invalid_range_and_config(clients):
    c, h = clients["operator"]
    bad = JOB_YAML.replace("{from: 0, to: 99}", "{from: 9, to: 3}")
    assert c.post("/api/jobs", json={"config_yaml": bad}, headers=h).status_code == 422
    assert c.post("/api/jobs", json={}, headers=h).status_code == 422
    assert c.post("/api/jobs", json={"config_yaml": "job: [", }, headers=h).status_code == 422


def test_lifecycle_and_audit(clients, engine):
    j = create(clients)
    jid = j["id"]
    assert op(clients, jid, "start").json()["state"] == "running"
    assert op(clients, jid, "pause").json()["state"] == "paused"      # нет активных блоков
    assert op(clients, jid, "resume").json()["state"] == "running"
    assert op(clients, jid, "stop").json()["state"] == "stopped"
    assert op(clients, jid, "resume").json()["state"] == "running"    # из stopped явно
    with Session(engine) as s:
        actions = [a.action for a in s.query(m.AuditLog).order_by(m.AuditLog.id)]
        assert {"job.create", "job.start", "job.pause", "job.resume", "job.stop"} <= set(actions)
        a = s.query(m.AuditLog).filter_by(action="job.pause").one()
        assert a.user_id is not None and a.actor == "operator"


def test_pause_waits_for_active_leases(clients, engine):
    j = create(clients)
    jid = j["id"]
    op(clients, jid, "start")
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="w1").one()
        s.add(m.RangeChunk(job_id=jid, range_start=0, range_end=9, next_id=0, status="leased", leased_by=w.id,
                           lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=60)))
        s.commit()
    # мягкая пауза: новых блоков нет, но текущий блок дорабатывается
    assert op(clients, jid, "pause").json()["state"] == "pausing"
    with Session(engine) as s:
        from lc_coordinator.services import jobs as svc
        s.execute(m.RangeChunk.__table__.update().where(m.RangeChunk.job_id == jid).values(status="done"))
        svc.settle(s, svc.get_job(s, jid))
        s.commit()
        assert svc.get_job(s, jid).state == "paused"


def test_completed_cannot_run_again_without_restart(clients, engine):
    j = create(clients)
    jid = j["id"]
    op(clients, jid, "start")
    with Session(engine) as s:
        s.execute(m.Job.__table__.update().where(m.Job.id == jid).values(state="completed"))
        s.commit()
    assert op(clients, jid, "start").status_code == 409
    assert op(clients, jid, "resume").status_code == 409
    r = op(clients, jid, "restart")
    assert r.status_code == 200 and r.json()["state"] == "created" and r.json()["attempt_no"] == 2


def test_update_live_threads_and_rates(clients, engine):
    j = create(clients)
    jid = j["id"]
    c, h = clients["operator"]
    with Session(engine) as s:
        w1 = s.query(m.Worker).filter_by(name="w1").one()
        v0, cv0 = s.get(m.Job, jid).desired_version, w1.config_version
        assert w1.desired["threads"] == 2
        # глобальный лимит 20 rps делится пропорционально потокам: w1=2, w2=4 (глобальное)
        assert w1.desired["rate_share"] == round(20 * 2 / 6, 4)
    r = c.patch(f"/api/jobs/{jid}/live", headers=h, json={"threads": {"w1": 10}, "global_rate_limit_rps": 5})
    assert r.status_code == 200
    with Session(engine) as s:
        w1 = s.query(m.Worker).filter_by(name="w1").one()
        assert s.get(m.Job, jid).desired_version == v0 + 1
        assert w1.config_version > cv0
        assert w1.desired["threads"] == 10
        # рост потоков не отключает глобальный лимит: сумма долей == 5 rps
        w2 = s.query(m.Worker).filter_by(name="w2").one()
        assert round(w1.desired["rate_share"] + w2.desired["rate_share"], 3) == 5.0
    assert c.patch(f"/api/jobs/{jid}/live", headers=h, json={"threads": {"nope": 1}}).status_code == 404
    assert c.patch(f"/api/jobs/{jid}/live", headers=h, json={"global_rate_limit_rps": 0}).status_code == 400


def test_add_and_disable_server(clients, engine):
    j = create(clients)
    jid = j["id"]
    new = {"name": "w3", "host": "10.0.0.3", "ssh_user": "u", "ssh_key": "/run/secrets/k3",
           "storage_path": "/data", "threads": 3}
    co, ho = clients["operator"]
    assert co.post(f"/api/jobs/{jid}/servers", json=new, headers=ho).status_code == 403   # только administrator
    ca, ha = clients["administrator"]
    r = ca.post(f"/api/jobs/{jid}/servers", json=new, headers=ha)
    assert r.status_code == 201 and r.json()["enrollment_token"]
    assert co.patch(f"/api/jobs/{jid}/servers/w3", json={"enabled": False}, headers=ho).json()["enabled"] is False
    assert co.patch(f"/api/jobs/{jid}/servers/zzz", json={"enabled": False}, headers=ho).status_code == 404
    with Session(engine) as s:
        w3 = s.query(m.Worker).filter_by(name="w3").one()
        assert w3.desired.get("disabled") is True


def seed_items(engine, jid):
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="w1").one()
        ch = m.RangeChunk(job_id=jid, range_start=0, range_end=9, next_id=10, status="done", leased_by=w.id)
        s.add(ch)
        s.flush()
        rows = {1: "completed", 2: "failed", 3: "not_found", 4: "retry_wait", 5: "forbidden"}
        for ext, st in rows.items():
            s.add(m.Item(job_id=jid, external_id=ext, status=st, chunk_id=ch.id, worker_id=w.id))
        s.flush()
        it = s.query(m.Item).filter_by(job_id=jid, external_id=1).one()
        s.add(m.MediaMetadata(item_id=it.id, title='He said "hi", ok\nnext', size=5))
        it5 = s.query(m.Item).filter_by(job_id=jid, external_id=2).one()
        s.add(m.MediaMetadata(item_id=it5.id, title="=HYPERLINK(\"http://evil\")", size=1))
        s.commit()
        return ch.id


def test_retry_failed_only_touches_errors(clients, engine):
    j = create(clients)
    jid = j["id"]
    cid = seed_items(engine, jid)
    r = op(clients, jid, "retry-failed")
    assert r.status_code == 200 and r.json()["requeued"] == 2     # failed + retry_wait
    with Session(engine) as s:
        st = {i.external_id: i.status for i in s.query(m.Item).filter_by(job_id=jid)}
        assert st == {1: "completed", 2: "pending", 3: "not_found", 4: "pending", 5: "forbidden"}
        ch = s.get(m.RangeChunk, cid)
        assert ch.status == "queued" and ch.retry_ids == [2, 4] and ch.next_id == 2


def test_items_filter_and_csv_export(clients, engine):
    j = create(clients)
    jid = j["id"]
    seed_items(engine, jid)
    c, _ = clients["viewer"]
    r = c.get(f"/api/jobs/{jid}/items", params={"status": "completed,failed"})
    assert r.json()["total"] == 2
    assert [i["id"] for i in r.json()["items"]] == [1, 2]
    assert c.get(f"/api/jobs/{jid}/items", params={"status": "bogus"}).status_code == 400
    assert c.get(f"/api/jobs/{jid}/items", params={"worker": "w1", "from_id": 3, "to_id": 4}).json()["total"] == 2
    assert c.get(f"/api/jobs/{jid}/items", params={"q": "hi"}).json()["total"] == 1
    csvr = c.get(f"/api/jobs/{jid}/items", params={"format": "csv", "status": "completed,failed"})
    assert csvr.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(csvr.text)))
    assert rows[0][:3] == ["id", "status", "reason_code"]
    title_i = rows[0].index("title")
    assert rows[1][title_i] == 'He said "hi", ok\nnext'            # корректное экранирование
    assert rows[2][title_i].startswith("'=")                        # CSV-инъекция обезврежена


def test_events_endpoint_and_filters(clients):
    j = create(clients)
    jid = j["id"]
    op(clients, jid, "start")
    c, _ = clients["viewer"]
    ev = c.get(f"/api/jobs/{jid}/events").json()
    ops = {e["op"] for e in ev}
    assert {"job.create", "job.start"} <= ops
    assert all(e["job_id"] == jid for e in ev)
    assert c.get(f"/api/jobs/{jid}/events", params={"q": "created"}).json()
    assert c.get(f"/api/jobs/{jid}/events", params={"level": "ERROR"}).json() == []


def test_stats_shape(clients, engine):
    j = create(clients)
    jid = j["id"]
    seed_items(engine, jid)
    c, _ = clients["viewer"]
    st = c.get(f"/api/jobs/{jid}").json()["stats"]
    assert st["total_ids"] == 100 and st["processed"] == 5
    assert st["downloaded"] == 1 and st["errors"] == 2 and st["found"] == 2
