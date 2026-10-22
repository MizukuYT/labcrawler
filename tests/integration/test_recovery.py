"""Условия остановки, фоновые процессы и восстановление координатора (разделы 10, 13; критерий 7)."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from lc_coordinator import db, models as m
from lc_coordinator.app import create_app
from lc_coordinator.config import JobConfig
from lc_coordinator.security import Settings
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import leasing, stopconds
from lc_coordinator.services import workers as wsvc
from tests.integration.conftest import wait_for
from tests.integration.test_agent_runner import FILE, Fleet, completed, conf_mock, expected_statuses  # noqa: F401
from tests.integration.test_agent_runner import fleet  # noqa: F401

OLD = datetime(2020, 1, 1, tzinfo=timezone.utc)


def yaml(to="9999", extra="", chunk=100, lease=30):
    rng = f"{{from: 0, to: {to}}}" if to else "{from: 0}"
    return (f"job:\n  range: {rng}\n  chunk_size: {chunk}\n  lease_seconds: {lease}\n{extra}servers:\n"
            "  - {name: w1, host: h, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 2}\n")


def mkjob(engine, **kw):
    with Session(engine) as s:
        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(yaml(**kw)), user=None)
        jobsvc.start(s, job.id)
        s.commit()
        return job.id


def fill_items(engine, jid, statuses: dict[int, str], chunk_done=(0, 99)):
    with Session(engine) as s:
        s.add(m.RangeChunk(job_id=jid, range_start=chunk_done[0], range_end=chunk_done[1], next_id=chunk_done[1] + 1,
                           status="done"))
        s.get(m.Job, jid).next_start = chunk_done[1] + 1
        for i in range(chunk_done[0], chunk_done[1] + 1):
            s.add(m.Item(job_id=jid, external_id=i, status=statuses.get(i, "not_found")))
        s.commit()


def evaluate(engine, jid, now=None):
    with Session(engine) as s:
        job = s.get(m.Job, jid)
        return stopconds.evaluate(s, job, now or datetime.now(timezone.utc), boot_time=OLD)


def test_consecutive_missing_is_off_by_default(engine):
    jid = mkjob(engine, to=None)
    fill_items(engine, jid, {})           # 100 подряд отсутствующих
    assert evaluate(engine, jid) is None   # раздел 10: по умолчанию выключено


def test_consecutive_missing_when_enabled(engine):
    jid = mkjob(engine, to=None, extra="  stop_on_consecutive_missing: 100\n")
    fill_items(engine, jid, {})
    assert evaluate(engine, jid) == "consecutive_missing"
    jid2 = mkjob(engine, to=None, extra="  stop_on_consecutive_missing: 100\n")
    fill_items(engine, jid2, {50: "completed"})                       # 49 подряд после найденного
    assert evaluate(engine, jid2) is None
    jid3 = mkjob(engine, to=None, extra="  stop_on_consecutive_missing: 40\n")
    fill_items(engine, jid3, {50: "forbidden"})                        # forbidden — не «отсутствует»
    assert evaluate(engine, jid3) == "consecutive_missing"


def test_time_limit_finishes_job(engine):
    jid = mkjob(engine, to=None, extra="  stop_after_seconds: 60\n")
    with Session(engine) as s:
        s.get(m.Job, jid).started_at = datetime.now(timezone.utc) - timedelta(seconds=61)
        s.commit()
    with Session(engine) as s:
        assert stopconds.apply(s, datetime.now(timezone.utc), OLD) == 1
        s.commit()
        j = s.get(m.Job, jid)
        assert j.state == "completed" and j.stop_reason == "time_limit"


def test_no_healthy_workers_fails_job_after_grace(engine):
    jid = mkjob(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.get(m.Job, jid).started_at = now - timedelta(seconds=420)
        s.commit()
    assert evaluate(engine, jid, now) == "no_healthy_workers"
    with Session(engine) as s:                                           # живой heartbeat снимает условие
        w = s.query(m.Worker).one()
        w.status, w.last_heartbeat_at = "online", now
        s.commit()
    assert evaluate(engine, jid, now) is None
    # после перезапуска координатора ждём grace, прежде чем судить о серверах
    with Session(engine) as s:
        w = s.query(m.Worker).one()
        w.last_heartbeat_at = now - timedelta(seconds=600)
        s.commit()
        job = s.get(m.Job, jid)
        assert stopconds.evaluate(s, job, now, boot_time=now - timedelta(seconds=5)) is None


def test_config_error_fails_job(engine):
    jid = mkjob(engine)
    with Session(engine) as s:
        j = s.get(m.Job, jid)
        j.config = {"job": {"range": {"from": 9, "to": 1}}, "servers": []}
        s.commit()
        assert stopconds.evaluate(s, j, datetime.now(timezone.utc), OLD) == "config_error"


def test_startup_recovery_requeues_and_settles(engine):
    jid = mkjob(engine)
    with Session(engine) as s:
        w = s.query(m.Worker).one()
        ch = leasing.lease(s, w.id)
        s.get(m.Job, jid).state = "stopping"                              # координатор «упал» посреди остановки
        s.commit()
    with Session(engine) as s:
        s.execute(m.RangeChunk.__table__.update().values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=5)))
        s.commit()
    with Session(engine) as s:
        stats = stopconds.recover_on_startup(s)
        s.commit()
        assert stats["reaped"] == 1
        assert s.get(m.Job, jid).state == "stopped"
        assert s.get(m.RangeChunk, ch.chunk_id).status == "queued"
        assert s.query(m.Event).filter_by(op="coordinator.start").count() == 1


def test_validating_job_is_completed_after_crash(engine):
    jid = mkjob(engine)
    with Session(engine) as s:
        s.get(m.Job, jid).state = "validating"
        s.commit()
        stopconds.recover_on_startup(s)
        s.commit()
        assert s.get(m.Job, jid).state == "running"


def test_database_outage_returns_503_with_retry_after(engine, pg_url):
    db.init_db(pg_url)
    app = create_app(Settings(session_secret="x"), background=False)

    def broken():
        raise OperationalError("select 1", {}, Exception("connection refused"))
        yield  # pragma: no cover

    app.dependency_overrides[db.get_session] = broken
    c = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    r = c.get("/api/workers")
    assert r.status_code in (401, 503)
    r = c.post("/api/workers/register", json={"name": "a", "enrollment_token": "b", "agent_version": "1"},
               headers={"X-Agent-Api": "1"})
    assert r.status_code == 503 and r.headers["retry-after"] == "5"


def test_background_loops_reap_leases_and_mark_offline(engine, pg_url):
    jid = mkjob(engine, lease=1)
    with Session(engine) as s:
        w = s.query(m.Worker).one()
        ch = leasing.lease(s, w.id)
        w.status, w.last_heartbeat_at = "online", datetime.now(timezone.utc) - timedelta(seconds=30)
        s.commit()
    db.init_db(pg_url)
    app = create_app(Settings(session_secret="x"), background=True, fast_s=0.2, alerts_s=0.3)
    with TestClient(app, base_url="https://testserver"):          # контекст запускает lifespan -> фоновые циклы
        import time
        end = time.monotonic() + 15
        while time.monotonic() < end:
            with Session(engine) as s:
                st = s.get(m.RangeChunk, ch.chunk_id).status
                wst = s.query(m.Worker).one().status
            if st == "queued" and wst == "offline":
                break
            time.sleep(0.2)
        assert st == "queued" and wst == "offline"
        with Session(engine) as s:
            codes = {e.error_code for e in s.query(m.Event).filter_by(op="alert.open")}
        assert "heartbeat_lost" in codes
        assert TestClient(app).get("/api/health").json()["db"] == "ok"


async def test_coordinator_restart_mid_job_loses_nothing(fleet, mock, live_coord, engine):
    """Критерий 7: перезапуск координатора посреди задания; агенты ждут и продолжают, дублей нет."""
    await conf_mock(mock, file_size=FILE, latency_ms=20)
    fleet.make_job(to=1499, chunk=100, threads=(("w1", 4), ("w2", 4)))
    a, b = await fleet.spawn("w1"), await fleet.spawn("w2")
    fleet.op("start")
    await wait_for(lambda: a.stats.checked + b.stats.checked > 150, what="работа идёт")
    with Session(engine) as s:
        confirmed_before = s.query(m.Item).filter(m.Item.status.in_(("completed", "not_found", "skipped", "forbidden"))).count()
    live_coord.stop()                                                       # координатор упал
    await asyncio.sleep(3)
    live_coord.start()                                                      # и поднялся заново (новый процесс/приложение)
    await wait_for(lambda: completed(fleet), timeout=180, what="завершение после рестарта координатора")
    items = fleet.items()
    assert len(items) == 1500 and len({i["id"] for i in items}) == 1500
    assert Counter(i["status"] for i in items) == expected_statuses(1500)
    assert len(items) >= confirmed_before                                   # подтверждённое не потеряно
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="coordinator.start").count() >= 2
        assert s.query(m.FileRec).count() == s.query(m.Item).filter_by(status="completed").count()   # без дублей файлов


def test_cli_create_job_from_to_equivalent(engine, pg_url, tmp_path, monkeypatch):
    """Раздел 3: эквивалент командной строки --from A --to B (нет --from -> 0, нет --to -> открытая граница)."""
    from lc_coordinator import cli

    cfg = tmp_path / "job.yaml"
    cfg.write_text("job:\n  threads: 2\nservers:\n  - {name: a, host: h, ssh_user: u, ssh_key: /k, storage_path: /d}\n", encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", pg_url)
    for args, exp in ((["--from", "5", "--to", "9"], (5, 9)), (["--from", "7"], (7, None)), (["--to", "4"], (0, 4)),
                      ([], (0, None)), (["--range", "[3,6]"], (3, 6))):
        assert cli.main(["create-job", str(cfg), *args]) == 0
    with Session(engine) as s:
        got = [(j.range_start, j.range_end) for j in s.query(m.Job).order_by(m.Job.id)]
    assert got == [(5, 9), (7, None), (0, 4), (0, None), (3, 6)]
    import pytest as _pt
    with _pt.raises(SystemExit):
        cli.main(["create-job", str(cfg), "--from", "9", "--to", "3"])             # A > B отклоняется


def test_short_loss_of_all_heartbeats_does_not_fail_a_running_job(engine):
    """Регрессия: пока координатор перезапускали и обновляли агентов, все серверы на минуту замолчали, и задание на 1000 ID закончилось ошибкой."""
    jid = mkjob(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.get(m.Job, jid).started_at = now - timedelta(hours=1)
        w = s.query(m.Worker).one()
        w.status, w.last_heartbeat_at = "offline", now - timedelta(seconds=150)           # молчат 2,5 минуты
        s.commit()
    assert evaluate(engine, jid, now) is None
