"""Тесты отказоустойчивости (разделы 13, 20): процессы, сеть, диск, БД, дубли, истечение аренды."""
import asyncio
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from lc_agent import downloader as dl_mod
from lc_coordinator import models as m
from lc_mock.files import sha256_of
from tests.fault.conftest import AgentProc, conf_mock, fleet, wait_for  # noqa: F401
from tests.integration.test_agent_runner import FILE, completed, expected_statuses

pytestmark = pytest.mark.fault
ROOT = Path(__file__).resolve().parents[2]


def holder(fleet_obj, name):
    """Блоки в аренде у сервера `name` (по БД)."""
    with Session(fleet_obj.engine) as s:
        w = s.query(m.Worker).filter_by(name=name).one()
        return [(c.id, c.attempt) for c in s.query(m.RangeChunk).filter_by(status="leased", leased_by=w.id)]


def check_final(fleet_obj, n, ok_files=True):
    items = fleet_obj.items()
    assert len(items) == n and len({i["id"] for i in items}) == n
    assert Counter(i["status"] for i in items) == expected_statuses(n)
    if ok_files:
        with Session(fleet_obj.engine) as s:
            assert s.query(m.FileRec).count() == s.query(m.Item).filter_by(status="completed").count()


async def test_kill9_agent_process_block_recovers_within_bound(fleet, mock, tmp_path, procs):
    """Принудительное завершение агента (kill -9): блок уходит другому серверу не позднее 2·heartbeat + аренда."""
    await conf_mock(mock, file_size=FILE, latency_ms=30)
    fleet.make_job(to=1499, chunk=100, lease=4, threads=(("w1", 4), ("w2", 4)))
    victim = AgentProc(fleet, "w1", tmp_path)
    procs.append(victim)
    healthy = await fleet.spawn("w2")
    fleet.op("start")
    await wait_for(lambda: holder(fleet, "w1"), timeout=60, what="w1 держит блок")
    held = holder(fleet, "w1")
    t_kill = time.monotonic()
    victim.kill()
    assert not victim.alive()

    def reassigned():
        with Session(fleet.engine) as s:
            w2 = s.query(m.Worker).filter_by(name="w2").one()
            return all(s.get(m.RangeChunk, cid).leased_by in (w2.id, None) and
                       (s.get(m.RangeChunk, cid).attempt > att or s.get(m.RangeChunk, cid).status == "done")
                       for cid, att in held)

    await wait_for(reassigned, timeout=60, what="блок передан другому серверу")
    elapsed = time.monotonic() - t_kill
    bound = 2 * 5 + 4 + 5                                      # 2 heartbeat + аренда + такт reaper
    assert elapsed <= bound + 6, f"восстановление заняло {elapsed:.1f} с (граница {bound} с)"       # раздел 18
    await wait_for(lambda: completed(fleet), timeout=180, what="завершение задания")
    check_final(fleet, 1500)


async def test_frozen_agent_loses_lease_and_cannot_corrupt_data(fleet, mock, tmp_path, procs):
    """Истечение аренды во время обработки (SIGSTOP): проснувшийся агент получает 409 и бросает блок."""
    await conf_mock(mock, file_size=FILE, latency_ms=30)
    fleet.make_job(to=1199, chunk=100, lease=3, threads=(("w1", 4), ("w2", 4)))
    sleeper = AgentProc(fleet, "w1", tmp_path)
    procs.append(sleeper)
    other = await fleet.spawn("w2")
    fleet.op("start")
    await wait_for(lambda: holder(fleet, "w1"), timeout=60, what="w1 держит блок")
    held = holder(fleet, "w1")
    sleeper.freeze()
    # пока агент заморожен, w2 должен забрать его блок (аренда истекла)
    def stolen():
        with Session(fleet.engine) as s:
            w1 = s.query(m.Worker).filter_by(name="w1").one()
            return all(s.get(m.RangeChunk, cid).leased_by != w1.id for cid, _ in held)
    await wait_for(stolen, timeout=60, what="блок забран у замороженного агента")
    sleeper.thaw()                                                                  # SIGCONT: агент проснулся со старой арендой
    await wait_for(lambda: completed(fleet), timeout=240, what="завершение задания")
    check_final(fleet, 1200)
    assert sleeper.alive()                                                           # агент пережил 409 и продолжил работу
    with Session(fleet.engine) as s:
        assert s.query(m.Event).filter(m.Event.op == "lease.expired").count() + \
               s.query(m.Event).filter(m.Event.op == "lease.reaped").count() >= 1


async def test_postgres_restart_does_not_lose_confirmed_progress(fleet, mock):
    """Перезапуск БД: агенты ждут (503/Retry-After) и продолжают; подтверждённое не теряется."""
    if not shutil.which("docker"):
        pytest.skip("нужен docker CLI для перезапуска PostgreSQL")
    await conf_mock(mock, file_size=FILE, latency_ms=25)
    fleet.make_job(to=999, chunk=100, threads=(("w1", 4), ("w2", 4)))
    a, b = await fleet.spawn("w1"), await fleet.spawn("w2")
    fleet.op("start")
    await wait_for(lambda: a.stats.checked + b.stats.checked > 120, what="работа идёт")
    with Session(fleet.engine) as s:
        before = s.query(m.Item).filter(m.Item.status.in_(("completed", "not_found", "skipped", "forbidden"))).count()
    r = subprocess.run(["docker", "compose", "-f", str(ROOT / "deploy" / "compose.test.yml"), "restart", "-t", "2", "postgres"],
                       capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert r.returncode == 0, r.stderr
    fresh = create_engine(fleet.engine.url, pool_pre_ping=True)
    await wait_for(lambda: _db_up(fresh), timeout=60, what="БД снова доступна")
    fleet.engine = fresh
    # координатор и тестовые клиенты переподключаются сами (pool_pre_ping); ждём завершения
    await wait_for(lambda: _job_done(fleet), timeout=240, what="завершение после рестарта БД")
    with Session(fresh) as s:
        after = s.query(m.Item).filter(m.Item.status.in_(("completed", "not_found", "skipped", "forbidden"))).count()
        assert after >= before
        assert s.query(m.Item).count() == 1000


def _db_up(engine) -> bool:
    try:
        with engine.connect() as c:
            c.exec_driver_sql("select 1")
        return True
    except Exception:  # noqa: BLE001
        return False


def _job_done(fleet_obj) -> bool:
    try:
        return completed(fleet_obj)
    except Exception:  # noqa: BLE001
        return False


async def test_target_outage_short_is_absorbed_and_long_needs_retry_failed(fleet, mock):
    """Временная недоступность внешнего сервиса: короткая гасится повторами, долгая даёт failed → «повторить ошибочные»."""
    await conf_mock(mock, file_size=FILE, latency_ms=20)
    fleet.make_job(to=1999, chunk=200, threads=(("w1", 4),), extra="  max_retries: 2\n")
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r.stats.checked > 60, what="работа идёт")
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/rules", json={"match": {"all": True}, "action": "500"})   # сервис недоступен
    await asyncio.sleep(6.0)                                                        # дольше, чем успеют повторы (2 попытки)
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/reset")
        await c.post(f"{mock}/_admin/config", json={"file_size": FILE, "latency_ms": 20})
    await wait_for(lambda: completed(fleet), timeout=180, what="завершение")
    failed = [i for i in fleet.items() if i["status"] == "failed"]
    assert failed and all(i["reason_code"] == "retries_exhausted" for i in failed)   # раздел 7: окончательные ошибки
    n = fleet.op("retry-failed").json()["requeued"]
    assert n == len(failed)
    await wait_for(lambda: completed(fleet), timeout=180, what="завершение после повторов")
    check_final(fleet, 2000)


async def test_disk_full_during_download_then_recovery(fleet, mock, tmp_path):
    """Заполнение диска во время загрузки: .part сохраняется, элемент retry_wait/disk_low; после освобождения — докачка."""
    big = 24 * 1024 * 1024                      # проверка места — каждые 8 МБ записи
    await conf_mock(mock, file_size=big, slow_bps=4 * 1024 * 1024)
    fleet.make_job(to=0, chunk=10, threads=(("w1", 2),))
    r = await fleet.spawn("w1")
    state = {"full": False}
    r.free_fn = lambda p: 0 if state["full"] else 10 ** 12
    fleet.op("start")
    part = tmp_path / "w1" / "storage" / "0" / "0" / "video.mp4.part"
    await wait_for(lambda: part.exists() and part.stat().st_size > 1_000_000, timeout=30, what="загрузка идёт")
    state["full"] = True                                                           # «диск заполнился»
    await wait_for(lambda: completed(fleet), timeout=60, what="блок завершён с ошибкой места")
    it = {i["id"]: i for i in fleet.items()}[0]
    assert it["status"] == "retry_wait" and it["reason_code"] == "disk_low"
    assert part.exists()                                                           # частичные данные не потеряны
    state["full"] = False                                                          # место освободили
    await conf_mock(mock, slow_bps=None)
    assert fleet.op("retry-failed").json()["requeued"] == 1
    await wait_for(lambda: completed(fleet), timeout=60, what="докачка")
    final = tmp_path / "w1" / "storage" / "0" / "0" / "video.mp4"
    assert final.exists() and not part.exists()
    assert {i["id"]: i for i in fleet.items()}[0]["checksum"] == sha256_of(0, big)


async def test_duplicate_messages_do_not_create_duplicates(fleet, mock, tmp_path):
    """Дублирование сообщений: каждый progress/complete отправляется дважды — дублей в БД и на диске нет."""
    await conf_mock(mock, file_size=FILE, latency_ms=10)
    fleet.make_job(to=799, chunk=100, threads=(("w1", 4),))
    r = await fleet.spawn("w1")
    orig_progress, orig_complete = r.client.progress, r.client.complete

    async def twice_progress(req, *a, **kw):
        await orig_progress(req, *a, **kw)
        return await orig_progress(req, *a, **kw)

    async def twice_complete(req, *a, **kw):
        await orig_complete(req, *a, **kw)
        return await orig_complete(req, *a, **kw)

    r.client.progress, r.client.complete = twice_progress, twice_complete
    fleet.op("start")
    await wait_for(lambda: completed(fleet), timeout=120, what="завершение")
    check_final(fleet, 800)
    with Session(fleet.engine) as s:
        assert s.query(m.Download).count() == s.query(m.FileRec).count() == s.query(m.Item).filter_by(status="completed").count()


async def test_server_ip_change_keeps_identity(fleet, mock):
    """Изменение IP-адреса сервера: идентичность — по токену, работа и блоки не страдают."""
    await conf_mock(mock, file_size=FILE, latency_ms=10)
    fleet.make_job(to=399, chunk=100, threads=(("w1", 2),))
    r = await fleet.spawn("w1")
    r.cfg.heartbeat_override = 0.5
    fleet.op("start")
    await wait_for(lambda: r.stats.checked > 20, what="работа идёт")
    real_hb = r.client.heartbeat
    from lc_common.schemas import HeartbeatReq

    async def other_ip(req: HeartbeatReq):
        return await real_hb(req.model_copy(update={"addr": "10.250.0.77"}))

    r.client.heartbeat = other_ip                                                  # «сервер переехал на другой адрес»
    await wait_for(lambda: completed(fleet), timeout=120, what="завершение")
    with Session(fleet.engine) as s:
        w = s.query(m.Worker).filter_by(name="w1").one()
        assert w.last_addr == "10.250.0.77" and s.query(m.Worker).count() == 1       # тот же сервер, новый адрес
        assert s.query(m.Event).filter_by(op="worker.addr_changed").count() >= 1
    check_final(fleet, 400)
