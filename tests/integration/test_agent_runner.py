"""Агенты + координатор + mock: динамическое распределение, живые изменения, отказы (критерии 2, 3, 4, 6, 8, 13)."""
import asyncio
import hashlib
from collections import Counter
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from lc_agent.client import CoordinatorClient
from lc_agent.config import AgentConfig
from lc_agent.runner import AgentRunner
from lc_coordinator import models as m
from lc_mock.files import sha256_of
from tests.integration.conftest import crash, wait_for

FILE = 20_000


def job_yaml(mock, base, to=1999, chunk=100, lease=30, threads=(("w1", 2), ("w2", 4), ("w3", 8)), rps=3000, extra=""):
    srv = "".join(
        f"  - {{name: {n}, host: 127.0.0.1, ssh_user: u, ssh_key: /k, threads: {t}, min_free_space_gb: 1, "
        f"storage_path: '{(base / n / 'storage').resolve()}'}}\n" for n, t in threads)
    return (f"job:\n  range: {{from: 0, to: {to}}}\n  chunk_size: {chunk}\n  lease_seconds: {lease}\n"
            f"  global_rate_limit_rps: {rps}\n  url_template: \"{mock}/{{id}}\"\n  allowed_hosts: [127.0.0.1]\n"
            f"  request_timeout_seconds: 10\n  retry_base_delay_seconds: 0.05\n  retry_max_delay_seconds: 0.5\n{extra}"
            f"servers:\n{srv}")


class Fleet:
    def __init__(self, clients, engine, live, mock, base):
        self.clients, self.engine, self.live, self.mock, self.base = clients, engine, live, mock, base
        self.runners: dict[str, AgentRunner] = {}
        self.tokens: dict[str, str] = {}
        self.job_id = 0

    def make_job(self, **kw):
        co, ho = self.clients["operator"]
        r = co.post("/api/jobs", json={"name": "fleet", "config_yaml": job_yaml(self.mock, self.base, **kw)}, headers=ho)
        assert r.status_code == 201, r.text
        self.job_id = r.json()["id"]
        self.tokens = r.json()["enrollment_tokens"]
        return self.job_id

    def op(self, name):
        co, ho = self.clients["operator"]
        return co.post(f"/api/jobs/{self.job_id}/{name}", headers=ho)

    def live_patch(self, **body):
        co, ho = self.clients["operator"]
        return co.patch(f"/api/jobs/{self.job_id}/live", json=body, headers=ho)

    def job(self):
        return self.clients["viewer"][0].get(f"/api/jobs/{self.job_id}").json()

    def items(self, **params):
        r = self.clients["viewer"][0].get(f"/api/jobs/{self.job_id}/items", params={"limit": 10000, **params})
        return r.json()["items"]

    def chunk_owners(self):
        with Session(self.engine) as s:
            names = {w.id: w.name for w in s.query(m.Worker)}
            return Counter(names[c.leased_by] for c in s.query(m.RangeChunk) if c.leased_by)

    async def spawn(self, name, hb=1.0, build_id=None, **cfg_kw):
        st = self.base / name
        cfg = AgentConfig(coordinator_url=self.live, name=name, state_dir=st / "state",
                          storage_path=(st / "storage").resolve(), enroll_token=self.tokens.get(name),
                          heartbeat_override=hb, poll_idle_s=0.2, flush_interval_s=0.5, **cfg_kw)
        r = AgentRunner(cfg, CoordinatorClient(self.live, max_wait=5))
        r.exec_fn = lambda *a: None          # настоящий execve в тестах недопустим (заменил бы процесс pytest)
        if build_id:
            r.build_id = build_id
        await r.start()
        self.runners[name] = r
        return r

    async def stop_all(self):
        for r in self.runners.values():
            try:
                await r.shutdown(timeout=5)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture()
async def fleet(lc_app, clients, engine, live_coord, mock, tmp_path):
    f = Fleet(clients, engine, live_coord, mock, tmp_path)
    yield f
    await f.stop_all()


async def conf_mock(mock, **kw):
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/config", json=kw)


def expected_statuses(n):
    exp = Counter()
    for i in range(n):
        if i % 10 == 0:
            exp["completed"] += 1
        elif i % 10 == 5:
            exp["skipped"] += 1
        elif i % 17 == 0:
            exp["forbidden"] += 1
        else:
            exp["not_found"] += 1
    return exp


def completed(fleet):
    return fleet.job()["state"] == "completed"


async def test_three_agents_split_work_dynamically(fleet, mock, tmp_path):
    await conf_mock(mock, file_size=FILE, latency_ms=15)
    fleet.make_job(to=1999)
    for n in ("w1", "w2", "w3"):
        await fleet.spawn(n)
    fleet.op("start")
    await wait_for(lambda: completed(fleet), timeout=420, what="завершение задания")   # с запасом: машина может быть занята

    items = fleet.items()
    assert len(items) == 2000 and len({i["id"] for i in items}) == 2000                        # критерии 1, 5
    assert Counter(i["status"] for i in items) == expected_statuses(2000)
    done = [i for i in items if i["status"] == "completed"]
    assert len(done) == 200
    for it in done[:15]:
        p = Path(it["local_path"])
        assert p.exists() and it["checksum"] == hashlib.sha256(p.read_bytes()).hexdigest() == sha256_of(it["id"], FILE)
    on_disk = [p for n in ("w1", "w2", "w3") for p in (tmp_path / n / "storage").rglob("video.mp4")]
    assert len(on_disk) == 200 and len({p.parent.name for p in on_disk}) == 200                # без дублей файлов
    assert not list(tmp_path.rglob("*.part"))
    skipped = [i for i in items if i["status"] == "skipped"]
    assert skipped and all(i["reason_code"] == "download_not_allowed" for i in skipped)
    md = next(tmp_path.rglob("5/5/metadata.json"), None) or next(tmp_path.rglob("metadata.json"))
    assert md.exists()
    per = fleet.chunk_owners()
    assert all(per[n] > 0 for n in ("w1", "w2", "w3")), per                                    # критерии 2, 3
    assert per["w3"] > per["w1"], per                                                          # быстрый взял больше


async def test_threads_change_on_the_fly(fleet, mock):
    await conf_mock(mock, file_size=FILE, latency_ms=30)
    fleet.make_job(to=100000, chunk=500, threads=(("w1", 2),))
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r.threads.limit == 2 and r.ctxs, what="старт обработки")
    assert fleet.live_patch(threads={"w1": 9}).status_code == 200
    await wait_for(lambda: r.threads.limit == 9, timeout=10, what="применение потоков на лету")   # критерий 4
    assert fleet.job()["state"] == "running"                                                    # без остановки задания
    fleet.live_patch(global_rate_limit_rps=50)
    await wait_for(lambda: abs(r.limiters.check.base_rate - 50) < 1e-6, timeout=10, what="новый лимит rps")
    assert r.threads.limit == 9 and r.limiters.check.base_rate == 50                           # потоки не меняют rps


async def test_agent_crash_block_reassigned(fleet, mock):
    await conf_mock(mock, file_size=FILE, latency_ms=25)
    fleet.make_job(to=1499, chunk=100, lease=3, threads=(("w1", 4), ("w2", 4)))
    a = await fleet.spawn("w1")
    b = await fleet.spawn("w2")
    fleet.op("start")
    await wait_for(lambda: a.ctxs and a.stats.checked > 20, what="агент w1 взял работу")
    held = [c.chunk.chunk_id for c in a.ctxs]
    crash(a)                                                                                    # kill -9
    await wait_for(lambda: completed(fleet), timeout=120, what="завершение после падения")      # критерий 6
    items = fleet.items()
    assert len(items) == 1500 and Counter(i["status"] for i in items) == expected_statuses(1500)
    with Session(fleet.engine) as s:
        for cid in held:
            ch = s.get(m.RangeChunk, cid)
            assert ch.status == "done"
    owners = fleet.chunk_owners()
    assert owners["w2"] >= len(held)                                                            # блоки погибшего досчитал w2
    done_ids = {i["id"] for i in items if i["status"] == "completed"}
    on_disk = [p.parent.name for n in ("w1", "w2") for p in (fleet.base / n / "storage").rglob("video.mp4")]
    assert len(on_disk) == len(set(on_disk)) == len(done_ids)                                   # критерий 5: ни одного дубля файла
    assert {int(x) for x in on_disk} == done_ids


async def test_stop_then_resume_keeps_checkpoints(fleet, mock):
    await conf_mock(mock, file_size=FILE, latency_ms=25)
    fleet.make_job(to=1999, chunk=200, threads=(("w1", 4),))
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r.stats.checked > 40, what="обработка пошла")
    assert fleet.op("stop").json()["state"] in ("stopping", "stopped")                          # немедленная остановка
    await wait_for(lambda: fleet.job()["state"] == "stopped", timeout=20, what="остановка")
    before = len(fleet.items())
    assert 0 < before < 2000
    with Session(fleet.engine) as s:
        # активные блоки возвращены в очередь без штрафа; контрольная точка может стоять на ID с незавершённой загрузкой,
        # поэтому повторная обработка безопасна: подтверждённые ID новому владельцу сообщаются (done_ids)
        assert s.query(m.RangeChunk).filter(m.RangeChunk.status == "leased").count() == 0
        assert s.query(m.RangeChunk).filter(m.RangeChunk.status == "queued").count() >= 1
    assert fleet.op("resume").json()["state"] == "running"
    await wait_for(lambda: completed(fleet), timeout=120, what="доработка после resume")
    assert Counter(i["status"] for i in fleet.items()) == expected_statuses(2000)


async def test_429_storm_lowers_request_rate(fleet, mock):
    await conf_mock(mock, file_size=FILE)
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/rate_limit", json={"rps": 20, "retry_after": 1})
    fleet.make_job(to=20000, chunk=500, threads=(("w1", 8),), rps=400)
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r.limiters.check.cuts >= 1, timeout=60, what="снижение ставки после 429")   # критерий 13
    assert r.limiters.check.rate < r.limiters.check.base_rate
    async with httpx.AsyncClient() as c:
        st = (await c.get(f"{mock}/_admin/stats")).json()
    assert st["by_status"].get("429", 0) > 0


async def test_graceful_restart_reuses_token_and_continues(fleet, mock, tmp_path):
    await conf_mock(mock, file_size=FILE, latency_ms=20)
    fleet.make_job(to=999, chunk=100, threads=(("w1", 4),))
    r1 = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r1.stats.checked > 30, what="работа идёт")
    await r1.shutdown(timeout=10)                                                               # SIGTERM: корректная остановка
    state = (tmp_path / "w1" / "state" / "state.json").read_text(encoding="utf-8")
    assert "token" in state
    fleet.tokens = {}                                                                           # токена регистрации больше нет
    r2 = await fleet.spawn("w1")                                                                # продолжает с сохранённым токеном
    await wait_for(lambda: completed(fleet), timeout=120, what="завершение после перезапуска агента")
    assert Counter(i["status"] for i in fleet.items()) == expected_statuses(1000)


async def test_low_disk_agent_receives_no_blocks(fleet, mock, tmp_path):
    fleet.make_job(to=999, chunk=100, threads=(("w1", 2),))
    co, ho = fleet.clients["operator"]
    with Session(fleet.engine) as s:
        s.query(m.Worker).filter_by(name="w1").one().min_free_space_gb = 10 ** 9      # резерв больше любого диска
        s.commit()
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: r.lease_denied == "low_disk", timeout=20, what="отказ в выдаче из-за места")   # критерий 9
    await asyncio.sleep(1.0)
    assert not r.ctxs and fleet.items() == []


async def test_partial_download_survives_agent_crash(fleet, mock, tmp_path):
    big = 6 * 1024 * 1024
    await conf_mock(mock, file_size=big, slow_bps=1 * 1024 * 1024)
    fleet.make_job(to=0, chunk=10, threads=(("w1", 2),))
    r1 = await fleet.spawn("w1")
    fleet.op("start")
    part = tmp_path / "w1" / "storage" / "0" / "0" / "video.mp4.part"
    await wait_for(lambda: part.exists() and part.stat().st_size > 1_500_000, timeout=30, what="частичная загрузка")
    crash(r1)
    await asyncio.sleep(0.3)
    await conf_mock(mock, slow_bps=None)
    assert part.exists()                                                                        # временный файл на месте
    r2 = await fleet.spawn("w1")                                                                # перезапуск агента
    await wait_for(lambda: completed(fleet), timeout=60, what="доработка после падения")
    final = tmp_path / "w1" / "storage" / "0" / "0" / "video.mp4"
    assert final.exists() and not part.exists()                                                 # критерий 8
    assert hashlib.sha256(final.read_bytes()).hexdigest() == sha256_of(0, big)
    items = {i["id"]: i for i in fleet.items()}
    assert items[0]["status"] == "completed" and items[0]["checksum"] == sha256_of(0, big)


async def test_soft_pause_releases_prefetched_and_finishes_current(fleet, mock):
    """Раздел 11.3: мягкая пауза не выдаёт новых блоков, текущие дорабатываются; нетронутые возвращаются сразу."""
    await conf_mock(mock, file_size=FILE, latency_ms=25)
    fleet.make_job(to=19999, chunk=400, threads=(("w1", 4),))
    r = await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: len(r.ctxs) == 2 and r.stats.checked > 20, what="один блок в работе и один предзапрошен")
    assert fleet.op("pause").json()["state"] == "pausing"
    await wait_for(lambda: fleet.job()["state"] == "paused", timeout=60, what="переход в paused")
    with Session(fleet.engine) as s:
        statuses = Counter(c.status for c in s.query(m.RangeChunk))
        assert statuses["leased"] == 0 and statuses["done"] >= 1               # текущий блок дорабатан до конца
        started_chunks = [c for c in s.query(m.RangeChunk) if c.next_id > c.range_start]
        assert all(c.status in ("done", "queued") for c in s.query(m.RangeChunk))
    checked_at_pause = r.stats.checked
    await asyncio.sleep(2.0)
    assert r.stats.checked == checked_at_pause and not r.ctxs                   # новых блоков не берёт
    assert fleet.op("resume").json()["state"] == "running"
    await wait_for(lambda: r.stats.checked > checked_at_pause + 20, timeout=30, what="работа продолжилась")


async def test_open_streams_policy_downloads_hls_through_agents(fleet, mock, tmp_path):
    """Политика open_streams: поток HLS (формат реального сервиса) скачивается агентом; шифрованный — нет."""
    await conf_mock(mock, file_size=FILE, latency_ms=5, hls_segments=6, hls_segment_bytes=5000)
    async with httpx.AsyncClient() as c:   # каждый 20-й материал (id % 20 == 15) — шифрованный поток
        await c.post(f"{mock}/_admin/rules", json=[{"match": {"mod": [20, 15]}, "action": "hls", "params": {"mode": "encrypted"}}])
    fleet.make_job(to=99, chunk=100, threads=(("w1", 4),), extra="  download_policy: open_streams\n")
    await fleet.spawn("w1")
    fleet.op("start")
    await wait_for(lambda: completed(fleet), timeout=240, what="завершение")
    items = {i["id"]: i for i in fleet.items()}
    assert len(items) == 100
    explicit = [i for i in range(100) if i % 10 == 0]
    stream = [i for i in range(100) if i % 10 == 5 and i % 20 != 15]
    protected = [i for i in range(100) if i % 20 == 15]
    assert all(items[i]["status"] == "completed" for i in explicit + stream)              # и файл, и поток скачаны
    assert all(items[i]["status"] == "skipped" and items[i]["reason_code"] == "protected_stream" for i in protected)
    root = tmp_path / "w1" / "storage"
    for i in stream:
        d = root / str(i)[:3] / str(i)
        assert (d / "video.mp4").exists() and Path(items[i]["local_path"]).exists()
        meta = __import__("json").loads((d / "metadata.json").read_text(encoding="utf-8"))
        assert meta["hls"]["kind"] == "hls" and meta["status"] == "completed"
    for i in protected:
        assert not (root / str(i)[:3] / str(i) / "video.mp4").exists()                    # шифрованное не скачано
