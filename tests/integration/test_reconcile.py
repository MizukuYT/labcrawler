"""Сверка файлов агента с реестром: копии, оставшиеся после гибели агента, удаляются (критерий 5)."""
import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from lc_agent import reconcile
from lc_common.paths import item_dir
from lc_common.schemas import HeldItem, ReconcileReq
from lc_coordinator import models as m
from lc_coordinator.services import ingest
from tests.integration.conftest import wait_for
from tests.integration.test_agent_runner import completed, conf_mock
from tests.integration.test_extensions_e2e import fleet_factory  # noqa: F401


# ----------------------------------------------------------------- сканирование диска

def write_meta(root: Path, i: int, **fields):
    d = item_dir(root, i)
    d.mkdir(parents=True, exist_ok=True)
    (d / "metadata.json").write_text(json.dumps({"id": i, **fields}), encoding="utf-8")
    return d


def test_scan_reports_only_completed_materials_with_job_id(tmp_path):
    write_meta(tmp_path, 100, status="completed", job_id=3)
    write_meta(tmp_path, 110, status="completed", job_id=3, title="тест")
    write_meta(tmp_path, 120, status="completed")                       # старая версия: job_id неизвестен — не трогаем
    write_meta(tmp_path, 130, status="skipped", job_id=3)               # найден, но не скачан
    write_meta(tmp_path, 140, status="failed", job_id=3)
    d = item_dir(tmp_path, 150)
    d.mkdir(parents=True)
    (d / "metadata.json").write_text("{не json", encoding="utf-8")
    d2 = item_dir(tmp_path, 160)
    d2.mkdir(parents=True)
    (d2 / "metadata.json").write_text(json.dumps({"id": "160", "status": "completed", "job_id": 3}), encoding="utf-8")
    assert sorted(reconcile.scan_completed(tmp_path)) == [(3, 100), (3, 110)]
    assert reconcile.scan_completed(tmp_path / "нет") == []


def test_scan_limit_and_batches(tmp_path):
    for i in range(30):
        write_meta(tmp_path, 1000 + i, status="completed", job_id=1)
    assert len(reconcile.scan_completed(tmp_path, limit=10)) == 10
    items = [(1, i) for i in range(2500)]
    assert [len(b) for b in reconcile.batches(items)] == [1000, 1000, 500]


# ----------------------------------------------------------------- решение координатора

def setup_job(s):
    from lc_coordinator.config import JobConfig
    from lc_coordinator.services import jobs as jobsvc
    from tests.conftest import JOB_YAML

    job, _ = jobsvc.create_job(s, JobConfig.load_yaml(JOB_YAML), user=None, name="r")
    other, _ = jobsvc.create_job(s, JobConfig.load_yaml(JOB_YAML.replace("w1", "w1").replace("to: 99", "to: 199")), user=None, name="r2")
    w1 = s.query(m.Worker).filter_by(name="w1").one()
    w2 = s.query(m.Worker).filter_by(name="w2").one()
    for ext, worker, status in ((10, w2, "completed"), (20, w1, "completed"), (30, w2, "failed"), (40, w2, "completed")):
        s.add(m.Item(job_id=job.id, external_id=ext, status=status, worker_id=worker.id))
    s.flush()
    return job, other, w1, w2


def test_duplicates_are_only_materials_completed_by_another_server(db_session):
    s = db_session
    job, other, w1, w2 = setup_job(s)
    req = ReconcileReq(items=[HeldItem(job_id=job.id, external_id=i) for i in (10, 20, 30, 40, 50)])
    got = ingest.reconcile(s, w1, req)
    assert sorted(d["external_id"] for d in got) == [10, 40]                 # 20 — свой, 30 — не завершён, 50 — неизвестен
    assert all(d["job_id"] == job.id for d in got)
    assert s.query(m.Event).filter_by(op="duplicate_download", result="reconciled").count() == 2
    assert ingest.reconcile(s, w2, req) and sorted(d["external_id"] for d in ingest.reconcile(s, w2, req)) == [20]   # зеркально


def test_other_jobs_and_unlinked_jobs_are_ignored(db_session):
    s = db_session
    job, other, w1, w2 = setup_job(s)
    assert ingest.reconcile(s, w1, ReconcileReq(items=[HeldItem(job_id=other.id, external_id=10)])) == []   # то же ID в другом задании
    assert ingest.reconcile(s, w1, ReconcileReq(items=[HeldItem(job_id=9999, external_id=10)])) == []       # задание не связано с агентом
    assert ingest.reconcile(s, w1, ReconcileReq(items=[])) == []


def test_reconcile_endpoint_is_agent_only_and_validated(env):
    a = env.agents["w1"]
    r = a.post("reconcile", {"items": [{"job_id": env.job_id, "external_id": 5}]})
    assert r.status_code == 200 and r.json() == {"duplicates": [], "settled": []}
    assert a.post("reconcile", {"items": [{"job_id": "x", "external_id": 5}]}).status_code == 422
    assert a.post("reconcile", {"items": [{"job_id": 1, "external_id": 1}] * 2001}).status_code == 422
    assert env.clients["viewer"][0].post(f"/api/workers/{a.id}/reconcile", json={"items": []}).status_code in (401, 403)


# ----------------------------------------------------------------- агент целиком

async def test_stray_copy_left_by_a_crashed_agent_is_removed_after_restart(fleet_factory, mock, engine, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=20_000)
    f.make_job(to=199, chunk=50, threads=(("w1", 4), ("w2", 4)))
    a, b = await f.spawn("w1"), await f.spawn("w2")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    items = f.items(status="completed")
    mine = next(i for i in items if i["worker"] == "w2")
    # «осиротевшая» копия: w1 успел скачать, но погиб до отчёта; материал тем временем скачал w2
    src = Path(mine["local_path"]).parent
    stray = item_dir(a.storage, mine["id"])
    shutil.copytree(src, stray)
    own = next(i for i in items if i["worker"] == "w1")
    assert (stray / "video.mp4").exists() and Path(own["local_path"]).exists()
    removed = await a._reconcile_once()
    assert removed == 1 and not stray.exists()                                   # лишняя копия удалена
    assert Path(own["local_path"]).exists()                                      # собственные материалы не тронуты
    assert Path(mine["local_path"]).exists()                                     # и копия владельца — тоже
    assert await a._reconcile_once() == 0 and await b._reconcile_once() == 0     # повторная сверка ничего не меняет
    assert all(isinstance(k, tuple) for k in a._settled | b._settled)
    n_settled = len(a._settled)
    assert await a._reconcile_once() == 0 and len(a._settled) == n_settled      # подтверждённое за сервером повторно не отправляется


async def test_reconcile_runs_by_itself_after_start(fleet_factory, mock, tmp_path):
    f = fleet_factory()
    await conf_mock(mock, file_size=20_000)
    f.make_job(to=99, chunk=50, threads=(("w1", 4), ("w2", 4)))
    a, b = await f.spawn("w1"), await f.spawn("w2")
    f.op("start")
    await wait_for(lambda: completed(f), timeout=120, what="завершение")
    mine = next(i for i in f.items(status="completed") if i["worker"] == "w2")
    stray = item_dir(a.storage, mine["id"])
    shutil.copytree(Path(mine["local_path"]).parent, stray)
    await a.shutdown(timeout=3)
    f.runners.pop("w1")
    await f.spawn("w1", reconcile_delay_s=0.3, reconcile_interval_s=1.0)         # перезапуск агента с теми же файлами
    await wait_for(lambda: not stray.exists(), timeout=60, what="фоновая сверка удалила лишнюю копию")


async def test_orphaned_part_file_is_removed_by_the_agent_itself(fleet_factory, mock, tmp_path):
    """Агент погиб посреди загрузки, блок ушёл другому серверу: недокачанный .part без владельца не лежит на диске вечно."""
    import time

    from lc_agent.journal import Journal

    f = fleet_factory()
    f.make_job(to=99, chunk=50, threads=(("w1", 4),))
    st = f.base / "w1"
    orphan = item_dir((st / "storage").resolve(), 7777)           # ID вне блоков этого агента
    orphan.mkdir(parents=True)
    (orphan / "video.mp4.part").write_bytes(b"x" * 1000)
    j = Journal(st / "state" / "journal.db")
    j.put(7777, {"item_id": 7777}, {}, str(orphan / "video.mp4.part"), str(orphan / "video.mp4"))
    with j._lock:
        j._db.execute("UPDATE downloads SET updated=? WHERE item_id=7777", (time.time() - 3600,))
        j._db.commit()
    j.close()
    a = await f.spawn("w1", reconcile_delay_s=0.3, reconcile_interval_s=1.0, stale_part_s=60.0)
    await wait_for(lambda: not orphan.exists(), timeout=60, what="агент удалил осиротевший .part")
    assert a.journal.get(7777) is None
