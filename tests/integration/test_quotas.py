"""Квоты на задания и пользователей (раздел 24, п. 6)."""
import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.services import quotas
from tests.conftest import JOB_YAML

SMALL = """
job:
  range: {from: 0, to: 99}
  threads: 2
  url_template: "http://mock.local/{id}"
servers:
  - {name: %s, host: 10.0.0.1, ssh_user: u, ssh_key: /k, storage_path: /d}
"""


def yaml_for(name, extra_job=""):
    return SMALL % name + extra_job


def create(c, h, name, cfg=None, **kw):
    return c.post("/api/jobs", json={"name": name, "config_yaml": cfg or yaml_for(name)}, headers=h)


def uid(engine, name):
    with Session(engine) as s:
        return s.query(m.User).filter_by(username=name).one().id


def set_quota(clients, engine, user, **q):
    c, h = clients["administrator"]
    r = c.put(f"/api/users/{uid(engine, user)}/quota", json=q, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_active_jobs_limit_denies_with_403_and_logs_denial(clients, engine):
    set_quota(clients, engine, "operator", max_active_jobs=2)
    co, ho = clients["operator"]
    assert create(co, ho, "a").status_code == 201 and create(co, ho, "b").status_code == 201
    r = create(co, ho, "c")
    assert r.status_code == 403 and "не более 2" in r.json()["detail"]
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="quota.denied", error_code="max_active_jobs").count() == 1
        assert s.query(m.AuditLog).filter_by(action="quota.denied").count() == 1
        assert s.query(m.Job).count() == 2
    # завершённые/остановленные задания место не занимают
    jid = co.get("/api/jobs").json()[0]["id"]
    co.post(f"/api/jobs/{jid}/start", headers=ho)
    co.post(f"/api/jobs/{jid}/stop", headers=ho)
    assert create(co, ho, "c").status_code == 201


def test_quota_applies_per_user_and_does_not_hit_others(clients, engine):
    set_quota(clients, engine, "operator", max_active_jobs=1)
    co, ho = clients["operator"]
    ca, ha = clients["administrator"]
    assert create(co, ho, "a").status_code == 201
    assert create(co, ho, "b").status_code == 403
    assert create(ca, ha, "x").status_code == 201 and create(ca, ha, "y").status_code == 201      # у администратора квоты нет


def test_ids_per_job_limit_and_open_range_needs_explicit_cap(clients, engine):
    set_quota(clients, engine, "operator", max_ids_per_job=500)
    co, ho = clients["operator"]
    assert create(co, ho, "ok").status_code == 201                                                    # 100 ID
    big = SMALL.replace("{from: 0, to: 99}", "{from: 0, to: 9999}") % "big"
    r = create(co, ho, "big", big)
    assert r.status_code == 403 and "500" in r.json()["detail"]
    open_ = SMALL.replace("{from: 0, to: 99}", "{from: 0}") % "open"
    r = create(co, ho, "open", open_)
    assert r.status_code == 403 and "max_id" in r.json()["detail"]
    capped = SMALL.replace("{from: 0, to: 99}", "{from: 0}") % "capped" + ""
    capped = capped.replace("  threads: 2\n", "  threads: 2\n  max_id: 299\n")
    assert create(co, ho, "capped", capped).status_code == 201
    stop_after = SMALL.replace("{from: 0, to: 99}", "{from: 0}") % "sa"
    stop_after = stop_after.replace("  threads: 2\n", "  threads: 2\n  stop_after_ids: 400\n")
    assert create(co, ho, "sa", stop_after).status_code == 201
    too_many = stop_after.replace("stop_after_ids: 400", "stop_after_ids: 600").replace("name: sa", "name: sa2")
    assert create(co, ho, "sa2", too_many).status_code == 403


def test_servers_per_job_limit(clients, engine):
    set_quota(clients, engine, "operator", max_servers_per_job=1)
    co, ho = clients["operator"]
    assert create(co, ho, "one").status_code == 201
    r = create(co, ho, "two", JOB_YAML)                                                               # в JOB_YAML два сервера
    assert r.status_code == 403 and "серверов" in r.json()["detail"]


def test_running_jobs_limit_checked_on_start_and_resume(clients, engine):
    set_quota(clients, engine, "operator", max_running_jobs=1)
    co, ho = clients["operator"]
    a = create(co, ho, "a", yaml_for("wa")).json()["id"]
    b = create(co, ho, "b", yaml_for("wb")).json()["id"]
    assert co.post(f"/api/jobs/{a}/start", headers=ho).status_code == 200
    r = co.post(f"/api/jobs/{b}/start", headers=ho)
    assert r.status_code == 403 and "одновременно" in r.json()["detail"]
    co.post(f"/api/jobs/{a}/pause", headers=ho)
    with Session(engine) as s:                                                                         # pausing -> paused
        from lc_coordinator.services import jobs as jobsvc

        jobsvc.settle(s, jobsvc.get_job(s, a))
        s.commit()
    assert co.post(f"/api/jobs/{b}/start", headers=ho).status_code == 200                             # место освободилось
    assert co.post(f"/api/jobs/{a}/resume", headers=ho).status_code == 403                            # а возобновить первое нельзя


def test_default_quota_applies_and_user_value_overrides(clients, engine):
    ca, ha = clients["administrator"]
    assert ca.put("/api/quotas/default", json={"max_active_jobs": 1}, headers=ha).status_code == 200
    co, ho = clients["operator"]
    assert create(co, ho, "a").status_code == 201 and create(co, ho, "b").status_code == 403
    set_quota(clients, engine, "operator", max_active_jobs=3)
    assert create(co, ho, "b").status_code == 201
    mine = co.get("/api/me/quota").json()
    assert mine["quota"]["max_active_jobs"] == 3 and mine["usage"]["active_jobs"] == 2


def test_quota_api_is_admin_only_and_validated(clients, engine):
    co, ho = clients["operator"]
    cv, hv = clients["viewer"]
    ca, ha = clients["administrator"]
    for c, h in ((co, ho), (cv, hv)):
        assert c.get("/api/users").status_code == 403
        assert c.put(f"/api/users/1/quota", json={"max_active_jobs": 5}, headers=h).status_code == 403
        assert c.put("/api/quotas/default", json={}, headers=h).status_code == 403
    assert ca.put("/api/users/9999/quota", json={}, headers=ha).status_code == 404
    assert ca.put(f"/api/users/{uid(engine, 'operator')}/quota", json={"max_active_jobs": -1}, headers=ha).status_code == 422
    users = ca.get("/api/users").json()
    assert {u["username"] for u in users} == {"viewer", "operator", "administrator"} and "password" not in str(users)
    assert ca.put(f"/api/users/{uid(engine, 'operator')}/quota", json={"max_active_jobs": 4}, headers=ha).status_code == 200
    with Session(engine) as s:
        assert s.query(m.AuditLog).filter_by(action="quota.set").count() == 1


def _job_with_files(engine, owner, sizes, name="q", extra_cfg=None):
    """Задание с готовыми скачанными файлами (напрямую в БД) — для проверки фонового контроля объёма."""
    from lc_coordinator.config import JobConfig
    from lc_coordinator.services import jobs as jobsvc

    cfg_text = yaml_for(name)
    if extra_cfg:
        cfg_text = cfg_text.replace("  threads: 2\n", "  threads: 2\n" + extra_cfg)
    with Session(engine) as s:
        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(cfg_text), user=None, name=name)
        job.created_by = owner
        jobsvc.start(s, job.id)
        for i, (size, dedup) in enumerate(sizes):
            it = m.Item(job_id=job.id, external_id=i * 10, status="completed")
            s.add(it)
            s.flush()
            dl = m.Download(item_id=it.id, attempt=1, status="completed")
            s.add(dl)
            s.flush()
            s.add(m.FileRec(download_id=dl.id, storage_path=f"/d/{i}/video.mp4", size=size, checksum=f"h{i}"))
        s.commit()
        return job.id


def test_job_byte_limit_stops_job_with_reason(engine):
    jid = _job_with_files(engine, None, [(400, False), (700, False)], extra_cfg="  limits: {max_total_bytes: 1000}\n")
    with Session(engine) as s:
        assert quotas.enforce_running(s) == [(jid, "quota_bytes")]
        s.commit()
        job = s.get(m.Job, jid)
        assert job.state in ("stopping", "stopped") and job.stop_reason == "quota_bytes"
        assert s.query(m.Event).filter_by(op="quota.exceeded", job_id=jid).count() == 1


def test_job_file_limit_and_below_limit_untouched(engine):
    jid = _job_with_files(engine, None, [(10, False)] * 3, name="f", extra_cfg="  limits: {max_files: 5}\n")
    with Session(engine) as s:
        assert quotas.enforce_running(s) == []
    jid2 = _job_with_files(engine, None, [(10, False)] * 5, name="f2", extra_cfg="  limits: {max_files: 5}\n")
    with Session(engine) as s:
        assert quotas.enforce_running(s) == [(jid2, "quota_files")]
        s.commit()
        assert s.get(m.Job, jid).state == "running"


def test_user_byte_quota_counts_all_jobs_of_the_user_and_ignores_duplicates(engine, clients):
    set_quota(clients, engine, "operator", max_total_bytes=1000)
    owner = uid(engine, "operator")
    jid = _job_with_files(engine, owner, [(300, False), (300, False)], name="u1")
    with Session(engine) as s:
        assert quotas.usage(s, owner)["total_bytes"] == 600 and quotas.enforce_running(s) == []
        f = s.query(m.FileRec).order_by(m.FileRec.id).first()
        f.dedup_of = None
    jid2 = _job_with_files(engine, owner, [(500, False)], name="u2")
    with Session(engine) as s:
        res = quotas.enforce_running(s)
        assert {r[1] for r in res} == {"quota_user_bytes"} and {r[0] for r in res} == {jid, jid2}
        s.commit()
    co, ho = clients["operator"]
    r = create(co, ho, "new")                                                                         # новая работа при исчерпанной квоте
    assert r.status_code == 403 and "объём" in r.json()["detail"]


def test_dedup_copies_do_not_count_toward_user_quota(engine):
    from lc_coordinator.models import FileRec

    owner = None
    jid = _job_with_files(engine, owner, [(300, False), (300, False)], name="d")
    with Session(engine) as s:
        files = s.query(FileRec).order_by(FileRec.id).all()
        files[1].dedup_of = files[0].id
        s.commit()
    jid2 = _job_with_files(engine, owner, [(10, False)], name="d2", extra_cfg="  limits: {max_total_bytes: 400}\n")
    with Session(engine) as s:
        # дубликат (300) не считается: у первого задания без квоты ничего не происходит
        job1_lim = s.get(m.Job, jid).config["job"]["limits"]
        assert job1_lim["max_total_bytes"] is None
        assert quotas.enforce_running(s) == []
