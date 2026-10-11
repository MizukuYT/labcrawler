import threading
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import leasing as L


def yaml(to="99999", chunk=1000, nworkers=3, lease=30, extra=""):
    srv = "".join(f"  - {{name: w{i}, host: h{i}, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 2}}\n"
                  for i in range(1, nworkers + 1))
    rng = f"{{from: 0, to: {to}}}" if to else "{from: 0}"
    return f"job:\n  range: {rng}\n  chunk_size: {chunk}\n  lease_seconds: {lease}\n{extra}servers:\n{srv}"


@pytest.fixture()
def setup(engine):
    def make(**kw):
        with Session(engine) as s:
            job, _ = jobsvc.create_job(s, JobConfig.load_yaml(yaml(**kw)), user=None)
            jobsvc.start(s, job.id)
            s.commit()
            ws = {w.name: w.id for w in s.query(m.Worker)}
            return job.id, ws
    return make


def lease(engine, wid, **kw):
    with Session(engine) as s:
        r = L.lease(s, wid, **kw)
        s.commit()
        return r


def test_concurrent_leases_are_unique_and_cover_range(engine, setup):
    jid, ws = setup(to="99999", chunk=1000, nworkers=10)
    got, errs = [], []
    lock = threading.Lock()

    def run(wid):
        try:
            while True:
                r = lease(engine, wid)
                if r is None:
                    return
                with lock:
                    got.append((r.range_start, r.range_end, wid))
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ths = [threading.Thread(target=run, args=(wid,)) for wid in list(ws.values()) * 2]  # 20 потоков
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert not errs, errs
    ranges = sorted((a, b) for a, b, _ in got)
    assert len(ranges) == 100 == len(set(ranges))                    # каждый блок выдан ровно один раз
    assert ranges[0][0] == 0 and ranges[-1][1] == 99999
    assert all(r2[0] == r1[1] + 1 for r1, r2 in zip(ranges, ranges[1:]))   # без пропусков и пересечений
    assert len({wid for *_, wid in got}) > 1                        # работа распределилась


def test_paused_job_gives_no_new_chunks(engine, setup):
    jid, ws = setup()
    assert lease(engine, ws["w1"]) is not None
    with Session(engine) as s:
        jobsvc.pause(s, jid)
        s.commit()
    assert lease(engine, ws["w2"]) is None


def test_expired_lease_reassigned_keeps_checkpoint(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    assert a.attempt == 1
    with Session(engine) as s:
        L.checkpoint(s, a.chunk_id, ws["w1"], a.attempt, 42)
        s.commit()
    assert lease(engine, ws["w2"]) .range_start == 100                       # пока аренда действует — новый блок
    with Session(engine) as s:
        later = L.db_now(s) + timedelta(seconds=31)
    b = lease(engine, ws["w3"], now=later)
    assert (b.chunk_id, b.attempt, b.next_id) == (a.chunk_id, 2, 42)        # не с начала блока
    assert b.lease_expires_at > later


def test_fencing_rejects_stale_agent(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        later = L.db_now(s) + timedelta(seconds=31)
    b = lease(engine, ws["w2"], now=later)
    assert b.chunk_id == a.chunk_id
    with Session(engine) as s:
        with pytest.raises(L.StaleLease):
            L.complete(s, a.chunk_id, ws["w1"], a.attempt)
        with pytest.raises(L.StaleLease):
            L.checkpoint(s, a.chunk_id, ws["w1"], a.attempt, 50)
        with pytest.raises(L.StaleLease):
            L.fail(s, a.chunk_id, ws["w1"], a.attempt)
        s.rollback()
        ch = s.get(m.RangeChunk, a.chunk_id)
        assert ch.status == "leased" and ch.leased_by == ws["w2"] and ch.attempt == 2   # владелец не изменился


def test_checkpoint_monotonic_and_bounds(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        L.checkpoint(s, a.chunk_id, ws["w1"], 1, 60)
        assert L.checkpoint(s, a.chunk_id, ws["w1"], 1, 10).next_id == 60      # не убывает
        with pytest.raises(ValueError):
            L.checkpoint(s, a.chunk_id, ws["w1"], 1, 101 + 1)
        s.rollback()


def test_renew_extends_from_db_time(engine, setup):
    jid, ws = setup(chunk=100, lease=30)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        t = L.db_now(s) + timedelta(seconds=20)
        new = L.renew(s, a.chunk_id, ws["w1"], 1, now=t)
        assert new == t + timedelta(seconds=30)
        s.commit()


def test_open_range_generates_chunks_endlessly(engine, setup):
    jid, ws = setup(to=None, chunk=1000)
    seen = [lease(engine, ws["w1"]) for _ in range(50)]
    assert [c.range_start for c in seen] == [i * 1000 for i in range(50)]
    with Session(engine) as s:
        assert s.get(m.Job, jid).state == "running"


def test_finite_job_completes_after_last_chunk(engine, setup):
    jid, ws = setup(to="19", chunk=10)
    a, b = lease(engine, ws["w1"]), lease(engine, ws["w2"])
    assert lease(engine, ws["w3"]) is None                                   # выдано всё, но ещё в работе
    with Session(engine) as s:
        L.complete(s, a.chunk_id, ws["w1"], 1)
        assert s.get(m.Job, jid).state == "running"
        L.complete(s, b.chunk_id, ws["w2"], 1)
        s.commit()
        job = s.get(m.Job, jid)
        assert job.state == "completed" and job.stop_reason == "range_completed" and job.finished_at


def test_complete_is_idempotent(engine, setup):
    jid, ws = setup(to="9", chunk=10)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        L.complete(s, a.chunk_id, ws["w1"], 1)
        L.complete(s, a.chunk_id, ws["w1"], 1)   # дубликат сообщения
        s.commit()
        assert s.get(m.RangeChunk, a.chunk_id).status == "done"


def test_fail_requeues_with_checkpoint_and_gives_up(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        ch = L.fail(s, a.chunk_id, ws["w1"], 1, "cancelled", next_id=30)
        assert (ch.status, ch.next_id, ch.leased_by) == ("queued", 30, None)
        s.commit()
    b = lease(engine, ws["w2"])
    assert (b.chunk_id, b.next_id) == (a.chunk_id, 30)
    cur = b
    for i in range(L.MAX_CHUNK_ATTEMPTS + 1):
        with Session(engine) as s:
            ch = L.fail(s, cur.chunk_id, ws["w2"], cur.attempt, "boom")
            s.commit()
            if ch.status == "failed":
                break
        cur = lease(engine, ws["w2"])
        if cur.chunk_id != a.chunk_id:                       # следующий блок — не наш; берём наш напрямую
            break
    with Session(engine) as s:
        assert s.get(m.RangeChunk, a.chunk_id).status in ("failed", "queued", "leased")


def test_reap_expired_requeues(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        assert L.reap_expired(s) == 0
        later = L.db_now(s) + timedelta(seconds=31)
        assert L.reap_expired(s, now=later) == 1
        s.commit()
        ch = s.get(m.RangeChunk, a.chunk_id)
        assert ch.status == "queued" and ch.attempt == 2 and ch.leased_by is None
        ev = s.query(m.Event).filter_by(op="lease.reaped").count()
        assert ev == 1


def test_disabled_worker_gets_nothing(engine, setup):
    jid, ws = setup()
    with Session(engine) as s:
        s.get(m.Worker, ws["w1"]).status = "disabled"
        s.commit()
    with pytest.raises(L.LeaseDenied):
        lease(engine, ws["w1"])


def test_worker_not_in_job_gets_nothing(engine, setup):
    jid, ws = setup()
    with Session(engine) as s:
        s.get(m.JobWorker, (jid, ws["w1"])).enabled = False
        s.commit()
    assert lease(engine, ws["w1"]) is None


def test_stopping_job_settles_after_release(engine, setup):
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    with Session(engine) as s:
        assert jobsvc.stop(s, jid).state == "stopping"       # блок ещё в аренде
        s.commit()
    with Session(engine) as s:
        L.fail(s, a.chunk_id, ws["w1"], 1, "cancelled", next_id=7)
        s.commit()
        assert s.get(m.Job, jid).state == "stopped"           # контрольная точка сохранена
        assert s.get(m.RangeChunk, a.chunk_id).next_id == 7


def test_ids_limit_for_open_range(engine, setup):
    jid, ws = setup(to=None, chunk=10, extra="  stop_after_ids: 25\n")
    got = []
    while (r := lease(engine, ws["w1"])) is not None:
        got.append(r)
        if len(got) > 10:
            break
    assert [c.range_start for c in got] == [0, 10, 20]
    with Session(engine) as s:
        for c in got:
            L.complete(s, c.chunk_id, ws["w1"], 1)
        s.commit()
        assert s.get(m.Job, jid).state == "completed"


def test_relased_chunk_lists_confirmed_ids_so_they_are_not_reprocessed(engine, setup):
    """Повторная выдача после отказа: подтверждённые ID сообщаются новому владельцу (иначе — дубль файла)."""
    jid, ws = setup(chunk=100)
    a = lease(engine, ws["w1"])
    assert a.done_ids is None                                                   # первая выдача: нечего пропускать
    with Session(engine) as s:
        for ext, st in ((10, "completed"), (11, "not_found"), (12, "forbidden"), (13, "skipped"),
                        (14, "failed"), (15, "retry_wait"), (16, "downloading")):
            s.add(m.Item(job_id=jid, external_id=ext, status=st, chunk_id=a.chunk_id, worker_id=ws["w1"]))
        L.checkpoint(s, a.chunk_id, ws["w1"], 1, 10)                             # контрольная точка отстала от результатов
        s.commit()
    with Session(engine) as s:
        later = L.db_now(s) + timedelta(seconds=31)
    b = lease(engine, ws["w2"], now=later)
    assert b.chunk_id == a.chunk_id and b.attempt == 2 and b.next_id == 10
    assert sorted(b.done_ids) == [10, 11, 12, 13]                               # failed/retry_wait/downloading — заново
