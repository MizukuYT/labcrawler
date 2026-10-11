import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.services import leasing

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc).isoformat()
ROOT = "/data/videos"


def item(i, status="found", **kw):
    return {"external_id": i, "status": status, "http_status": 200, "attempts": 1, **kw}


def done_item(i, path=None, size=1000):
    return item(i, "completed", title=f"video {i}", source_url=f"http://mock/{i}", download_url=f"http://mock/f/{i}",
                mime="video/mp4", size=size, checksum="ab" * 32, discovered_at=NOW, downloaded_at=NOW,
                local_path=path or f"{ROOT}/{str(i)[:3]}/{i}/video.mp4", download_attempt=1)


def start(env, who="w2"):
    a = env.agents[who]
    a.heartbeat(resources={"disk_free": 100 * 1024 ** 3})
    ch = a.lease().json()
    return a, ch


def progress(a, ch, items, next_id=None, attempt=None):
    return a.post("progress", {"chunk_id": ch["chunk_id"], "attempt": attempt or ch["attempt"],
                               "next_id": next_id if next_id is not None else ch["range_start"] + len(items),
                               "items": items})


def counts(engine, jid):
    with Session(engine) as s:
        return {
            "items": s.scalar(select(func.count()).select_from(m.Item).where(m.Item.job_id == jid)),
            "meta": s.scalar(select(func.count()).select_from(m.MediaMetadata)),
            "downloads": s.scalar(select(func.count()).select_from(m.Download)),
            "files": s.scalar(select(func.count()).select_from(m.FileRec)),
        }


def test_resending_same_batch_creates_no_duplicates(env, engine):
    a, ch = start(env)
    batch = [done_item(1), done_item(2), item(3, "not_found", http_status=404, source_url="http://mock/3"),
             item(4, "skipped", reason_code="download_not_allowed", source_url="http://mock/4")]
    for _ in range(3):
        r = progress(a, ch, batch, next_id=5)
        assert r.status_code == 200 and r.json()["saved"] == 4
    c = counts(engine, env.job_id)
    assert c == {"items": 4, "meta": 2, "downloads": 2, "files": 2}      # критерий 5; метаданные только у найденных
    with Session(engine) as s:
        f = s.query(m.FileRec).join(m.Download).join(m.Item).filter(m.Item.external_id == 1).one()
        assert f.storage_path == f"{ROOT}/1/1/video.mp4" and f.checksum == "ab" * 32 and f.server_name == "w2"
        assert s.get(m.RangeChunk, ch["chunk_id"]).next_id == 5


def test_not_found_items_get_no_metadata_row(env, engine):
    a, ch = start(env)
    progress(a, ch, [item(i, "not_found", http_status=404, source_url=f"http://mock/{i}") for i in range(1, 30)], next_id=30)
    c = counts(engine, env.job_id)
    assert c["items"] == 29 and c["meta"] == 0


def test_completed_is_not_regressed_by_late_message(env, engine):
    a, ch = start(env)
    progress(a, ch, [done_item(1)])
    progress(a, ch, [item(1, "found", title="video 1")])
    progress(a, ch, [item(1, "failed", reason_code="boom")])
    with Session(engine) as s:
        it = s.query(m.Item).filter_by(external_id=1).one()
        assert it.status == "completed"
        assert s.query(m.FileRec).count() == 1


def test_failed_then_success_on_retry(env, engine):
    a, ch = start(env)
    progress(a, ch, [item(7, "failed", reason_code="retries_exhausted", attempts=4)])
    progress(a, ch, [done_item(7)])
    with Session(engine) as s:
        it = s.query(m.Item).filter_by(external_id=7).one()
        assert it.status == "completed" and it.attempts == 4


def test_path_outside_storage_is_rejected(env, engine):
    a, ch = start(env)
    for bad in ("/etc/passwd", f"{ROOT}/../etc/passwd", "/data/videos2/x", f"{ROOT}/1/\x00x"):
        r = progress(a, ch, [done_item(1, path=bad)])
        assert r.status_code == 422, bad
    assert counts(engine, env.job_id)["items"] == 0                      # ничего не сохранено
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="path_rejected").count() >= 1


def test_stale_agent_is_rejected_and_data_untouched(env, engine):
    a, ch = start(env, "w1")
    b = env.agents["w2"]
    b.heartbeat(resources={"disk_free": 100 * 1024 ** 3})
    progress(a, ch, [item(1, "not_found", http_status=404)], next_id=2)        # легитимный прогресс a
    with Session(engine) as s:
        later = leasing.db_now(s) + timedelta(seconds=31)
        got = leasing.lease(s, uuid.UUID(b.id), now=later)
        s.commit()
    assert got.chunk_id == ch["chunk_id"] and got.attempt == 2 and got.next_id == 2
    # b подтверждает ID 2..; затем «проснувшийся» a пытается переписать результат
    r_b = progress(b, {"chunk_id": got.chunk_id, "attempt": 2, "range_start": 2}, [done_item(2)], next_id=3)
    assert r_b.status_code == 200
    stale = progress(a, ch, [item(2, "failed", reason_code="late"), item(3, "not_found")], next_id=4)
    assert stale.status_code == 409                                              # Review Focus 1
    with Session(engine) as s:
        assert s.query(m.Item).filter_by(external_id=2).one().status == "completed"
        assert s.query(m.Item).filter_by(external_id=3).count() == 0
        assert s.get(m.RangeChunk, ch["chunk_id"]).next_id == 3
    assert a.post("complete", {"chunk_id": ch["chunk_id"], "attempt": 1}).status_code == 409


def test_item_outside_chunk_and_unknown_status_rejected(env, engine):
    a, ch = start(env)
    assert progress(a, ch, [item(5000)]).status_code == 422
    assert progress(a, ch, [item(1, "weird")]).status_code == 422
    assert counts(engine, env.job_id)["items"] == 0


def test_batch_is_atomic(env, engine):
    a, ch = start(env)
    r = progress(a, ch, [item(1, "not_found"), item(2, "weird")], next_id=3)
    assert r.status_code == 422
    assert counts(engine, env.job_id)["items"] == 0
    with Session(engine) as s:
        assert s.get(m.RangeChunk, ch["chunk_id"]).next_id == ch["range_start"]      # next_id не сдвинут


def test_duplicate_download_on_other_server_is_ignored(env, engine):
    a, ch = start(env, "w1")
    b = env.agents["w2"]
    b.heartbeat(resources={"disk_free": 100 * 1024 ** 3})
    progress(a, ch, [done_item(1, path=f"{ROOT}/1/1/video.mp4")], next_id=0)     # next_id не сдвигаем: ID 1 будет повторён
    with Session(engine) as s:
        later = leasing.db_now(s) + timedelta(seconds=31)
        got = leasing.lease(s, uuid.UUID(b.id), now=later)
        s.commit()
    r = progress(b, {"chunk_id": got.chunk_id, "attempt": got.attempt, "range_start": 0}, [done_item(1)], next_id=2)
    assert r.status_code == 200
    assert r.json()["duplicates"] == [1]          # агент b удалит свою лишнюю копию
    with Session(engine) as s:
        it = s.query(m.Item).filter_by(external_id=1).one()
        assert it.worker_id == uuid.UUID(a.id)                                    # файл остаётся за первым
        assert s.query(m.FileRec).count() == 1
        assert s.query(m.Event).filter_by(op="duplicate_download").count() == 1


def test_failure_after_item_insert_keeps_next_id_in_sync(env, engine):
    """Контрольная точка и результаты — в одной транзакции."""
    a, ch = start(env)
    r = progress(a, ch, [item(1, "not_found"), item(2, "not_found")], next_id=3)
    assert r.status_code == 200
    with Session(engine) as s:
        assert s.get(m.RangeChunk, ch["chunk_id"]).next_id == 3
        assert s.query(m.Item).count() == 2


def test_downloading_progress_then_completion_single_download_row(env, engine):
    a, ch = start(env)
    progress(a, ch, [item(1, "downloading", size=1000, download_attempt=1, bytes_done=300)])
    progress(a, ch, [item(1, "downloading", size=1000, download_attempt=1, bytes_done=800)])
    progress(a, ch, [done_item(1)])
    with Session(engine) as s:
        d = s.query(m.Download).one()
        assert d.status == "completed" and d.bytes_done == 1000 and d.checksum == "ab" * 32
        assert s.query(m.FileRec).count() == 1
