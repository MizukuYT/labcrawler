"""Нагрузочные тесты (раздел 20): большой диапазон, десятки агентов, сотни потоков, медленные ответы, множество
отсутствующих ID, ограничение внешнего сервиса, одновременная загрузка больших файлов.

Запуск: pytest -m load -s     (объёмы настраиваются переменными LC_LOAD_*; результаты — tests/load/results.json)
"""
import asyncio
import json as _json
import json
import os
import statistics
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from lc_common.schemas import API_VERSION
from lc_coordinator import models as m
from tests.load.conftest import job_yaml, wait_for

pytestmark = pytest.mark.load
RESULTS = Path(__file__).parent / "results.json"


def record(name: str, data: dict) -> None:
    cur = json.loads(RESULTS.read_text(encoding="utf-8")) if RESULTS.exists() else {}
    cur[name] = {**data, "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    RESULTS.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")


def pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(len(vals) * p / 100))]


def env_int(name, default):
    return int(os.environ.get(name, default))


# ------------------------------------------------------------------ 1. большой диапазон, десятки агентов (по API)

async def sim_agent(base: str, name: str, token: str, wid: str, lat: dict, errors: list, stop: asyncio.Event,
                    storage: str, B: int = 500, key: bytes | None = None, stale: list | None = None):
    """Имитация агента: берёт блоки, шлёт результаты пачками по B ID (как настоящий), завершает блок.
    409 (аренда утрачена) — штатный исход: блок уже отдан другому, результат не теряется (stale — их список).
    Сообщения подписываются ключом сервера (как у настоящего агента: координатор требует подпись)."""
    from lc_common import signing

    stale = stale if stale is not None else []
    h = {"Authorization": f"Bearer {token}", "X-Agent-Api": API_VERSION, "Content-Type": "application/json"}

    class Signed:
        def __init__(self, client):
            self.client = client

        async def post(self, path, json=None):
            raw = _json.dumps(json, separators=(",", ":")).encode() if json is not None else b""
            hh = signing.sign_request(key, "POST", path, raw) if key else {}
            return await self.client.post(path, content=raw or None, headers=hh)

    async with httpx.AsyncClient(base_url=base, headers=h, timeout=60) as raw_client:
        c = Signed(raw_client)
        # без сведений о диске выдача блоков запрещена (fail-safe), поэтому имитация шлёт heartbeat как настоящий агент
        await c.post(f"/api/workers/{wid}/heartbeat", json={"agent_version": "1.0.0", "resources": {
            "disk_free": 10 ** 12, "disk_total": 10 ** 12, "cpu_percent": 5.0, "ram_total": 10 ** 10, "ram_used": 10 ** 9}})

        async def beat():                       # настоящий агент шлёт heartbeat каждые 5 с
            while not stop.is_set():
                await c.post(f"/api/workers/{wid}/heartbeat", json={"agent_version": "1.0.0", "resources": {
                    "disk_free": 10 ** 12, "disk_total": 10 ** 12, "cpu_percent": 5.0}})
                await asyncio.sleep(5)

        hb = asyncio.create_task(beat())

        async def call(kind, path, body=None):
            t = time.perf_counter()
            r = await c.post(f"/api/workers/{wid}/{path}", json=body)
            lat.setdefault(kind, []).append(time.perf_counter() - t)
            return r

        while not stop.is_set():
            r = await call("lease", "lease")
            if r.status_code == 204:
                await asyncio.sleep(0.2)
                continue
            if r.status_code != 200:
                errors.append(("lease", r.status_code))
                await asyncio.sleep(0.5)
                continue
            ch = r.json()
            for start in range(ch["next_id"], ch["range_end"] + 1, B):
                end = min(start + B - 1, ch["range_end"])
                items = []
                for i in range(start, end + 1):
                    if i % 10 == 0:
                        items.append({"external_id": i, "status": "completed", "http_status": 200, "attempts": 1, "title": f"v{i}",
                                      "size": 1000, "mime": "video/mp4", "checksum": "ab" * 32, "download_attempt": 1,
                                      "local_path": f"{storage}/{str(i)[:3]}/{i}/video.mp4", "bytes_done": 1000})
                    else:
                        items.append({"external_id": i, "status": "not_found", "http_status": 404, "attempts": 1})
                r = await call("progress", "progress", {"chunk_id": ch["chunk_id"], "attempt": ch["attempt"], "next_id": end + 1, "items": items})
                if r.status_code == 409:        # аренда истекла при перегрузке и блок передан другому: штатно, блок бросаем
                    stale.append(ch["chunk_id"])
                    break
                if r.status_code != 200:
                    errors.append(("progress", r.status_code, r.text[:100]))
                    break
            else:
                r = await call("complete", "complete", {"chunk_id": ch["chunk_id"], "attempt": ch["attempt"]})
                if r.status_code == 409:
                    stale.append(ch["chunk_id"])
                elif r.status_code != 200:
                    errors.append(("complete", r.status_code))
        hb.cancel()


async def test_large_range_with_dozens_of_agents(load, tmp_path):
    """Большое число идентификаторов и десятки агентов: корректность, пропускная способность, задержки API."""
    N = env_int("LC_LOAD_IDS", 300_000)
    AGENTS = env_int("LC_LOAD_AGENTS", 30)
    yaml = job_yaml(load.mock, tmp_path, to=N - 1, chunk=5000, agents=AGENTS, threads=4)
    load.make_job(yaml)
    # серверы нужно «зарегистрировать» вручную: у имитации нет настоящего агента
    import httpx as hx
    lat: dict = {}
    errors: list = []
    stale: list = []
    stop = asyncio.Event()
    load.start_job()
    tasks = []
    t0 = time.perf_counter()
    for name, tok in load.tokens.items():
        r = hx.post(f"{load.coord}/api/workers/register", headers={"X-Agent-Api": API_VERSION},
                    json={"name": name, "enrollment_token": tok, "agent_version": "1.0.0"})
        assert r.status_code == 200, r.text
        wid, token = r.json()["worker_id"], r.json()["token"]
        key = bytes.fromhex(r.json()["signing_key"]) if r.json().get("signing_key") else None
        tasks.append(asyncio.create_task(sim_agent(load.coord, name, token, wid, lat, errors, stop,
                                                   str((tmp_path / name / 'storage').resolve()), key=key, stale=stale)))
    await wait_for(lambda: load.state() == "completed", timeout=1800, step=1.0, what="завершение большого задания")
    elapsed = time.perf_counter() - t0
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    with Session(load.engine) as s:
        n_items = s.query(m.Item).filter_by(job_id=load.job_id).count()
        n_dist = s.query(m.Item.external_id).filter_by(job_id=load.job_id).distinct().count()
        n_done = s.query(m.Item).filter_by(job_id=load.job_id, status="completed").count()
        n_files = s.query(m.FileRec).count()
    assert not errors, errors[:5]                                       # ни одной ошибки сервера (5xx) и т. п.
    assert n_items == n_dist == N                                       # без потерь и дублей
    assert n_done == n_files == (N + 9) // 10
    res = {"ids": N, "agents": AGENTS, "elapsed_s": round(elapsed, 1), "ids_per_s": round(N / elapsed),
           "stale_leases": len(stale),
           **{f"{k}_p50_ms": round(1000 * statistics.median(v), 1) for k, v in lat.items()},
           **{f"{k}_p95_ms": round(1000 * pct(v, 95), 1) for k, v in lat.items()},
           **{f"{k}_p99_ms": round(1000 * pct(v, 99), 1) for k, v in lat.items()},
           "requests": {k: len(v) for k, v in lat.items()}}
    record("api_large_range", res)
    print("\n", json.dumps(res, ensure_ascii=False))
    assert res["progress_p95_ms"] < 10000      # 30 агентов в замкнутом цикле насыщают один процесс координатора


# ------------------------------------------------------------------ 2. сотни потоков (реальные агенты)

async def run_real(load, tmp_path, *, to, chunk, agents, threads, mock_cfg=None, extra="", rps=100000, timeout=900,
                   req_timeout=30):
    if mock_cfg:
        load.mock_post("/_admin/config", mock_cfg)
    load.make_job(job_yaml(load.mock, tmp_path, to=to, chunk=chunk, agents=agents, threads=threads, rps=rps, extra=extra,
                           req_timeout=req_timeout))
    for name in load.tokens:
        await load.spawn(name)
    load.start_job()
    t0 = time.perf_counter()
    await wait_for(lambda: load.state() == "completed", timeout=timeout, step=1.0, what="завершение")
    return time.perf_counter() - t0


async def test_hundreds_of_parallel_threads(load, tmp_path):
    """≥ 100 параллельных операций: 6 агентов × 40 потоков = 240 потоков проверок; mock подтверждает параллелизм."""
    N = env_int("LC_LOAD_THREADS_IDS", 12000)
    elapsed = await run_real(load, tmp_path, to=N - 1, chunk=1000, agents=6, threads=40, mock_cfg={"latency_ms": 100})
    st = load.mock_stats()
    items = sum(load.statuses().values())
    res = {"ids": N, "agents": 6, "threads_per_agent": 40, "total_threads": 240, "mock_latency_ms": 100,
           "elapsed_s": round(elapsed, 1), "ids_per_s": round(N / elapsed), "mock_max_inflight": st["max_inflight"],
           "mock_requests": st["total"]}
    record("real_hundreds_of_threads", res)
    print("\n", json.dumps(res, ensure_ascii=False))
    assert items == N
    assert st["max_inflight"] >= 100                                     # раздел 18: не менее 100 параллельных операций


async def test_slow_http_responses(load, tmp_path):
    """Медленные ответы (1 с на запрос): задание завершается без ошибок, потоки перекрывают задержку."""
    N = env_int("LC_LOAD_SLOW_IDS", 2400)
    # запас по тайм-аутам: mock на Windows отдаёт ~30–130 запросов/с, при нехватке памяти на машине очередь к нему растёт
    elapsed = await run_real(load, tmp_path, to=N - 1, chunk=400, agents=3, threads=100, mock_cfg={"latency_ms": 1000},
                             req_timeout=120, timeout=1500)
    c = load.statuses()
    res = {"ids": N, "mock_latency_ms": 1000, "total_threads": 300, "elapsed_s": round(elapsed, 1),
           "ids_per_s": round(N / elapsed), "failed": c.get("failed", 0)}
    record("real_slow_responses", res)
    print("\n", json.dumps(res, ensure_ascii=False))
    with Session(load.engine) as s:           # для разбора: какие ID закончились ошибкой и почему
        bad = [(i.external_id, i.reason_code, i.http_status, i.attempts)
               for i in s.query(m.Item).filter_by(job_id=load.job_id, status="failed")]
        ev = [(e.op, e.error_code, (e.message or "")[:90]) for e in
              s.query(m.Event).filter(m.Event.job_id == load.job_id, m.Event.level.in_(("ERROR", "WARNING"))).limit(6)]
    assert c.get("failed", 0) == 0 and sum(c.values()) == N, (bad, ev)


async def test_mostly_missing_ids(load, tmp_path):
    """Большое число отсутствующих ID (по умолчанию 90 % — 404): максимальная скорость обхода."""
    N = env_int("LC_LOAD_MISSING_IDS", 20000)
    elapsed = await run_real(load, tmp_path, to=N - 1, chunk=2000, agents=5, threads=40, mock_cfg={"file_size": 2048},
                             timeout=2400)
    c = load.statuses()
    res = {"ids": N, "total_threads": 200, "elapsed_s": round(elapsed, 1), "ids_per_s": round(N / elapsed),
           "not_found": c.get("not_found", 0), "completed": c.get("completed", 0)}
    record("real_mostly_missing", res)
    print("\n", json.dumps(res, ensure_ascii=False))
    assert sum(c.values()) == N and c["not_found"] > 0.5 * N


async def test_external_service_rate_limit(load, tmp_path):
    """Ограничение внешнего сервиса (429): частота запросов к нему снижается, задание не рассыпается."""
    N = env_int("LC_LOAD_429_IDS", 4000)
    load.mock_post("/_admin/rate_limit", {"rps": 60, "retry_after": 1})
    load.mock_post("/_admin/config", {"file_size": 2048})
    load.make_job(job_yaml(load.mock, tmp_path, to=N - 1, chunk=500, agents=3, threads=30, rps=500,
                           extra="  max_retries: 12\n"))
    for name in load.tokens:
        await load.spawn(name)
    load.start_job()
    samples = []
    t0 = time.perf_counter()
    while load.state() != "completed" and time.perf_counter() - t0 < 900:
        await asyncio.sleep(2)
        samples.append((time.perf_counter() - t0, load.mock_stats()))
    st = samples[-1][1]
    tl = {x["t"]: x for x in st["timeline"]}
    ts = sorted(tl)
    first = ts[: max(1, len(ts) // 4)]
    last = ts[-max(1, len(ts) // 4):]

    def share429(keys):
        total = sum(tl[k]["requests"] for k in keys)
        return sum(tl[k].get("429", 0) for k in keys) / total if total else 0.0

    c = load.statuses()
    res = {"ids": N, "mock_limit_rps": 60, "share_429_first_quarter": round(share429(first), 3),
           "share_429_last_quarter": round(share429(last), 3), "total_429": st["by_status"].get("429", 0),
           "elapsed_s": round(time.perf_counter() - t0, 1), "final": dict(c)}
    record("real_external_rate_limit", res)
    print("\n", json.dumps(res, ensure_ascii=False))
    assert load.state() == "completed" and sum(c.values()) == N
    assert res["total_429"] > 0
    assert res["share_429_last_quarter"] <= res["share_429_first_quarter"] + 0.05      # нагрузка адаптивно снижается


async def test_simultaneous_big_downloads(load, tmp_path):
    """Одновременная загрузка больших файлов: 10 файлов × 64 МБ параллельно, контрольные суммы сходятся."""
    from lc_mock.files import sha256_of

    size = env_int("LC_LOAD_FILE_MB", 64) * 1024 * 1024
    elapsed = await run_real(load, tmp_path, to=99, chunk=100, agents=3, threads=10,
                             mock_cfg={"file_size": size}, timeout=900)
    with Session(load.engine) as s:
        done = s.query(m.Item).filter_by(job_id=load.job_id, status="completed").count()
        files = s.query(m.FileRec).all()
        sample = files[0]
    total = sum(f.size or 0 for f in files)
    ids = sorted({int(Path(f.storage_path).parent.name) for f in files})
    assert done == len(files) == 10 and total == 10 * size
    first_id = int(Path(sample.storage_path).parent.name)
    assert sample.checksum == sha256_of(first_id, size)
    res = {"files": done, "file_mb": size // 1024 // 1024, "total_mb": total // 1024 // 1024, "elapsed_s": round(elapsed, 1),
           "aggregate_mb_per_s": round(total / 1024 / 1024 / elapsed, 1)}
    record("real_big_downloads", res)
    print("\n", json.dumps(res, ensure_ascii=False))
