"""Раздел 24 «сквозь» систему: живой координатор + агенты + mock (подпись, трассировка, очереди, дедупликация,
репликация, пропускная способность, автомасштабирование, адаптивные блоки)."""
import asyncio
import hashlib
import os
import time
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from tests.conftest import _free_port
from tests.integration.conftest import LiveCoord, wait_for
from tests.integration.test_agent_runner import Fleet, completed, conf_mock, job_yaml

FILE = 20_000


@pytest.fixture()
async def fleet_factory(lc_app, clients, engine, mock, tmp_path):
    made: list[tuple[LiveCoord, Fleet]] = []

    def make(settings_kw=None, app_kw=None, mock_url=None) -> Fleet:
        lc = LiveCoord(_free_port(), settings_kw, {"control_s": 0.4, "notify_s": 0.4, **(app_kw or {})})
        lc.start()
        f = Fleet(clients, engine, lc, mock_url or mock, tmp_path)
        made.append((lc, f))
        return f

    yield make
    for lc, f in made:
        await f.stop_all()
        lc.stop()


def spans_of(fleet, chunk_id=None):
    fleet.live.app.state.traces.flush()
    with Session(fleet.engine) as s:
        q = s.query(m.TraceSpan)
        if chunk_id is not None:
            q = q.filter(m.TraceSpan.chunk_id == chunk_id)
        return list(q.order_by(m.TraceSpan.started_at))


# ------------------------------------------------------------------ подпись + трассировка


async def test_signed_and_traced_run_end_to_end(fleet_factory, mock, engine):
    f = fleet_factory({"signing_mode": "required"})
    await conf_mock(mock, file_size=FILE, latency_ms=5)
    f.make_job(to=199, chunk=50, threads=(("w1", 4),))
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    assert a.client.signing_key is not None                                       # агент подписывает всё
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="agent.signature_rejected").count() == 0
        assert s.query(m.Item).filter_by(status="completed").count() == 20
        chunk = s.query(m.RangeChunk).filter_by(job_id=f.job_id).order_by(m.RangeChunk.id).first()
        assert chunk.trace_id and len(chunk.trace_id) == 32
    tr = f.clients["viewer"][0].get(f"/api/traces/{chunk.trace_id}")
    assert tr.status_code == 200, tr.text
    spans = tr.json()["spans"]
    names = [sp["name"] for sp in spans]
    assert any("/lease" in n for n in names) and "agent.chunk" in names and "agent.check_batch" in names
    assert any("/progress" in n for n in names) and any("/complete" in n for n in names)
    assert any(n == "agent.download" for n in names)
    root = next(sp for sp in spans if sp["depth"] == 0)
    assert "/lease" in root["name"] and root["span_id"] == chunk.trace_id[:16] and root["service"] == "coordinator"
    agent_chunk = next(sp for sp in spans if sp["name"] == "agent.chunk")
    assert agent_chunk["parent_id"] == root["span_id"] and agent_chunk["depth"] == 1
    assert agent_chunk["service"] == "agent:w1" and agent_chunk["duration_ms"] > 0
    for sp in spans:
        if sp["name"] in ("agent.check_batch", "agent.download") or "/progress" in sp["name"] or "/complete" in sp["name"]:
            assert sp["parent_id"] == agent_chunk["span_id"], sp["name"]           # единое дерево, а не россыпь спанов
    assert set(tr.json()["services"]) == {"coordinator", "agent:w1"}
    listing = f.clients["viewer"][0].get("/api/traces", params={"job_id": f.job_id}).json()
    assert {x["trace_id"] for x in listing} >= {chunk.trace_id} and all(x["errors"] == 0 for x in listing)


async def test_trace_sampling_zero_disables_spans(fleet_factory, mock, engine):
    f = fleet_factory({"trace_sample": 0.0})
    await conf_mock(mock, file_size=FILE)
    f.make_job(to=99, chunk=50, threads=(("w1", 4),))
    await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=90, what="завершение")
    with Session(engine) as s:
        assert s.query(m.RangeChunk).filter(m.RangeChunk.trace_id.is_not(None)).count() == 0
    assert spans_of(f) == []


# ------------------------------------------------------------------ раздельные очереди проверки и загрузки


async def test_downloads_do_not_block_checks_and_queue_is_visible(fleet_factory, mock, engine):
    f = fleet_factory()
    # медленные загрузки (≈ 1 с на файл), один рабочий очереди загрузок
    await conf_mock(mock, file_size=100_000, slow_bps=100_000)
    f.make_job(to=299, chunk=100, threads=(("w1", 8),), extra="")
    co, ho = f.clients["operator"]
    a = await f.spawn("w1")
    co.patch(f"/api/jobs/{f.job_id}/live", json={"download_threads": {"w1": 1}}, headers=ho)
    f.op("start")
    await wait_for(lambda: a.dl_threads == 1, timeout=30, what="применён download_threads=1")
    await wait_for(lambda: a.stats.checked >= 100, timeout=60, what="проверки идут")
    # к моменту, когда ВСЕ ID блока проверены, скачано лишь несколько файлов: очередь загрузок отдельная
    assert a.dl_queue.qsize() + a.dl_queue.inflight >= 3
    done_dl = a.stats.dl_n
    assert a.stats.checked >= 100 and done_dl < a.stats.found
    met = a._metrics()
    assert met["download_threads"] == 1 and met["download_queue_size"] >= 1 and met["check_queue_size"] >= 0
    assert met["download_queue_oldest_s"] >= 0.0
    await wait_for(lambda: completed(f), timeout=180, what="завершение")
    assert a.dl_queue.qsize() == 0 and a.dl_queue.inflight == 0
    ins = f.clients["viewer"][0].get(f"/api/jobs/{f.job_id}/insights").json()
    w = next(x for x in ins["workers"] if x["name"] == "w1")
    assert w["download_threads"] == 1 and "check_queue" in w


async def test_download_workers_resize_on_the_fly(fleet_factory, mock):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE)
    f.make_job(to=49, chunk=50, threads=(("w1", 8),))
    a = await f.spawn("w1")
    co, ho = f.clients["operator"]
    f.op("start")
    await wait_for(lambda: a.dl_queue.workers == 4, timeout=30, what="по умолчанию min(t, max(2, t//2)) = 4")
    co.patch(f"/api/jobs/{f.job_id}/live", json={"download_threads": {"w1": 7}}, headers=ho)
    await wait_for(lambda: a.dl_queue.workers == 7, timeout=30, what="рост до 7")
    co.patch(f"/api/jobs/{f.job_id}/live", json={"download_threads": {"w1": 2}}, headers=ho)
    await wait_for(lambda: a.dl_queue.workers == 2, timeout=30, what="сжатие до 2")


# ------------------------------------------------------------------ дедупликация по контрольной сумме


async def test_identical_files_are_hardlinked_and_marked_as_duplicates(fleet_factory, mock, engine, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE, content_groups=3)           # файлы ID 0,10,20,… — три разных содержимых
    f.make_job(to=99, chunk=50, threads=(("w1", 4),))
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    files = sorted((tmp_path / "w1" / "storage").rglob("video.mp4"))
    assert len(files) == 10
    inodes = {os.stat(p).st_ino for p in files}
    assert len(inodes) == 3                                                       # три уникальных содержимых = три копии на диске
    assert max(os.stat(p).st_nlink for p in files) >= 3
    with Session(engine) as s:
        dups = s.query(m.FileRec).filter(m.FileRec.dedup_of.is_not(None)).count()
        assert dups == 7                                                          # 10 файлов - 3 оригинала
        assert s.query(m.FileRec).filter(m.FileRec.dedup_of.is_(None)).count() == 3
    ins = f.clients["viewer"][0].get(f"/api/jobs/{f.job_id}/insights").json()
    assert ins["dedup"]["duplicates"] == 7 and ins["dedup"]["saved_bytes"] == 7 * FILE and ins["dedup"]["mode"] == "link"
    meta = [p for p in (tmp_path / "w1" / "storage").rglob("metadata.json") if '"dedup"' in p.read_text(encoding="utf-8")]
    assert len(meta) == 7                                                         # у дубликатов помечено, что они ссылки
    for p in files:
        assert hashlib.sha256(p.read_bytes()).hexdigest() in {hashlib.sha256(q.read_bytes()).hexdigest() for q in files}


async def test_dedup_off_keeps_independent_copies(fleet_factory, mock, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE, content_groups=3)
    f.make_job(to=99, chunk=50, threads=(("w1", 4),), extra="  dedup: {mode: 'off'}\n")
    await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    files = list((tmp_path / "w1" / "storage").rglob("video.mp4"))
    assert len({os.stat(p).st_ino for p in files}) == 10


# ------------------------------------------------------------------ репликация в хранилище


async def test_files_are_replicated_to_directory_store_and_reported(fleet_factory, mock, engine, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE)
    repl = tmp_path / "bucket"
    f.make_job(to=99, chunk=50, threads=(("w1", 4),),
               extra=f"  replication: {{enabled: true, kind: dir, path: '{repl.as_posix()}', prefix: archive}}\n")
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")

    def replicated():
        with Session(engine) as s:
            return s.query(m.FileRec).filter(m.FileRec.replicated_at.is_not(None)).count()
    await wait_for(lambda: replicated() >= 10, timeout=60, what="реплики основных файлов 10 материалов")
    stored = sorted((repl / "archive").rglob("video.mp4"))
    assert len(stored) == 10
    for p in stored:
        src = tmp_path / "w1" / "storage" / p.relative_to(repl / "archive")
        assert p.read_bytes() == src.read_bytes()
    with Session(engine) as s:
        rec = s.query(m.FileRec).filter(m.FileRec.replicated_at.is_not(None)).first()
        assert rec.replica_uri.startswith("file:") and rec.replica_error is None
    ins = f.clients["viewer"][0].get(f"/api/jobs/{f.job_id}/insights").json()
    assert ins["replication"]["replicated"] == 10 and ins["replication"]["errors"] == 0 and ins["replication"]["pending"] == 0
    await wait_for(lambda: a.journal.repl_counts().get("done") == 10, timeout=30, what="журнал агента отметил все реплики")
    assert a.repl_queue.qsize() == 0


async def test_replication_delete_local_keeps_metadata_only(fleet_factory, mock, engine, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE)
    repl = tmp_path / "bucket"
    f.make_job(to=49, chunk=50, threads=(("w1", 4),),
               extra=f"  replication: {{enabled: true, kind: dir, path: '{repl.as_posix()}', delete_local: true}}\n")
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    await wait_for(lambda: a.journal.repl_counts().get("done") == 5, timeout=60, what="реплики готовы")
    await asyncio.sleep(0.5)
    local = tmp_path / "w1" / "storage"
    assert not list(local.rglob("video.mp4")) and len(list(local.rglob("metadata.json"))) == 10   # 5 скачанных + 5 «найден, но скачивать нельзя»
    assert len(list(local.rglob("replicated.json"))) == 5
    assert len(list(repl.rglob("video.mp4"))) == 5


async def test_bad_replication_target_does_not_break_the_job(fleet_factory, mock, engine, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE)
    f.make_job(to=49, chunk=50, threads=(("w1", 4),),
               extra="  replication: {enabled: true, kind: s3, endpoint_url: 'http://127.0.0.1:1', bucket: nope,"
                     " access_key_ref: '/нет/такого', secret_key_ref: '/нет/такого'}\n")
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение при недоступном хранилище")
    assert a.repl_error and "секрет" in a.repl_error
    assert f.job()["stats"]["downloaded"] == 5


# ------------------------------------------------------------------ пропускная способность


async def test_bandwidth_cap_is_applied_and_limits_throughput(fleet_factory, mock, engine):
    f = fleet_factory()
    size = 400_000
    await conf_mock(mock, file_size=size)
    f.make_job(to=99, chunk=50, threads=(("w1", 4),), extra="  bandwidth: {limit_mbps: 8}\n")        # 8 Мбит/с = 1 МБ/с
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: a.limiters.bandwidth.rate is not None, timeout=30, what="доля скорости доставлена агенту")
    assert a.limiters.bandwidth.rate == pytest.approx(1_000_000, rel=0.05)
    t0, n0 = time.monotonic(), a.limiters.bandwidth.total
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    el, moved = time.monotonic() - t0, a.limiters.bandwidth.total - n0
    assert a.limiters.bandwidth.total >= 10 * size                                        # все 4 МБ прошли через ограничитель
    assert moved <= 1_000_000 * el + 350_000, (moved, el)                                  # не быстрее доли (+ короткий всплеск)
    assert el < 1.0 or moved >= 0.4 * 1_000_000 * el, (moved, el)                          # и не стоит на месте
    ins = f.clients["viewer"][0].get(f"/api/jobs/{f.job_id}/insights").json()
    assert ins["bandwidth"]["limit_mbps"] == 8 and ins["bandwidth"]["shares"]["w1"] == pytest.approx(8, rel=0.05)


async def test_bandwidth_shares_follow_demand_and_cap_can_be_removed_live(fleet_factory, mock, engine):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE)
    f.make_job(to=19999, chunk=100, threads=(("w1", 4), ("w2", 4)), extra="  bandwidth: {limit_mbps: 80}\n")
    a, b = await f.spawn("w1"), await f.spawn("w2")
    co, ho = f.clients["operator"]
    f.op("start")
    await wait_for(lambda: a.limiters.bandwidth.rate and b.limiters.bandwidth.rate, timeout=40, what="доли выданы")
    assert a.limiters.bandwidth.rate + b.limiters.bandwidth.rate <= 80 * 125_000 * 1.001      # сумма долей <= потолка
    co.patch(f"/api/jobs/{f.job_id}/live", json={"bandwidth_limit_mbps": 0}, headers=ho)         # снять ограничение
    await wait_for(lambda: a.limiters.bandwidth.rate is None and b.limiters.bandwidth.rate is None, timeout=40,
                   what="ограничение снято на лету")
    f.op("stop")


# ------------------------------------------------------------------ автомасштабирование и адаптивные блоки


async def test_autoscale_promotes_standby_server_when_eta_is_long(fleet_factory, mock, engine):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE, latency_ms=30)
    yaml_extra = "  autoscale: {enabled: true, min_servers: 1, scale_up_eta_s: 3, scale_down_eta_s: 0, cooldown_s: 0}\n"
    f.make_job(to=2999, chunk=100, threads=(("w1", 2), ("w2", 8)), extra=yaml_extra)
    # w2 — резервный сервер
    with Session(engine) as s:
        l = s.query(m.JobWorker).join(m.Worker).filter(m.Worker.name == "w2").one()
        l.standby, l.enabled = True, False
        s.commit()
    a, b = await f.spawn("w1"), await f.spawn("w2")
    f.op("start")
    await wait_for(lambda: a.stats.checked > 20, timeout=60, what="w1 работает")
    assert b.stats.checked == 0                                                             # резерв не получает блоков
    await wait_for(lambda: b.stats.checked > 20, timeout=90, what="автомасштабирование подключило w2")
    with Session(engine) as s:
        ev = s.query(m.Event).filter_by(op="autoscale.up").all()
        assert ev and "w2" in ev[0].message
        assert s.query(m.AuditLog).filter_by(action="autoscale.up", actor="autoscale").count() >= 1
        assert s.query(m.JobWorker).join(m.Worker).filter(m.Worker.name == "w2").one().enabled is True
    f.op("stop")


async def test_adaptive_chunks_follow_server_speed(fleet_factory, mock, engine):
    f = fleet_factory()
    await conf_mock(mock, file_size=FILE, latency_ms=10)
    extra = "  adaptive_chunks: {enabled: true, target_seconds: 10, min_size: 10, max_size: 800}\n"
    f.make_job(to=4999, chunk=100, threads=(("w1", 16),), extra=extra)
    a = await f.spawn("w1")
    f.op("start")
    await wait_for(lambda: f.job()["stats"]["chunks"].get("done", 0) >= 4, timeout=120, what="несколько блоков завершено")
    f.op("stop")
    with Session(engine) as s:
        sizes = [c.range_end - c.range_start + 1 for c in s.query(m.RangeChunk).order_by(m.RangeChunk.id)]
    assert sizes[0] == 100                                                                  # холодный старт: обычный chunk_size
    assert max(sizes) > 100 and all(10 <= x <= 800 for x in sizes)                            # блоки выросли по скорости сервера
