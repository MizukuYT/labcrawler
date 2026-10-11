"""Сквозной прогон ВСЕЙ системы на настоящем kinescope.io: координатор + БД + миграции + агент + подпись сообщений.

    python scripts/live_system_run.py                       # диапазон из 5 ID вокруг известного материала, 360p
    python scripts/live_system_run.py --id 200673499 --around 2 --max-height 360 --out live-system

Отличие от scripts/live_download.py: там проверяется только загрузчик агента, здесь — весь контур: PostgreSQL (чистая БД,
миграции Alembic), координатор (HTTP, роли, CSRF, подпись сообщений в режиме required), регистрация агента по одноразовому
токену, аренда блока, проверка каждого ID на реальном сервисе (политика open_streams: скачивается только то, что сервис открыто
отдаёт анонимному клиенту), загрузка HLS, SHA-256, отчёт координатору и результаты в API. Нагрузка на сервис минимальна:
несколько запросов (лимит 1 запрос/с) и один материал.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
for sub in ("common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

DB_NAME = "lc_live"


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fresh_database(admin_url: str) -> str:
    u = make_url(admin_url)
    eng = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)"))
        c.execute(text(f"CREATE DATABASE {DB_NAME}"))
    eng.dispose()
    url = u.set(database=DB_NAME).render_as_string(hide_password=False)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")                                 # настоящие миграции, а не create_all
    return url


async def main_async(a) -> int:
    from lc_agent.client import CoordinatorClient
    from lc_agent.config import AgentConfig
    from lc_agent.runner import AgentRunner
    from lc_coordinator import db
    from lc_coordinator.app import create_app
    from lc_coordinator.security import Role, Settings, create_user
    from sqlalchemy.orm import Session

    url = fresh_database(os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://lc:lc@localhost:5433/lc_test"))
    print(f"БД {DB_NAME}: схема создана миграциями Alembic до head")
    db.init_db(url)
    with Session(db.get_engine()) as s:
        create_user(s, "operator", "pw-operator-live-1", Role.operator)
        s.commit()
    port = free_port()
    app = create_app(Settings(session_secret="live-run", secure_cookies=False, require_wss=False, signing_mode="required",
                              balancer_ram_limit=100.0, node_id="live-1"), fast_s=1.0, alerts_s=5.0, cluster_s=1.0)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        await asyncio.sleep(0.1)
    base = f"http://127.0.0.1:{port}"
    print(f"координатор запущен: {base} (подпись сообщений: required)")

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    lo, hi = a.id - a.around, a.id + a.around
    yaml = (f"job:\n  range: {{from: {lo}, to: {hi}}}\n  chunk_size: 10\n  threads: 2\n  global_rate_limit_rps: {a.rps}\n"
            f"  request_timeout_seconds: 30\n  hls_max_height: {a.max_height}\n"
            f"servers:\n  - {{name: live-agent, host: 127.0.0.1, ssh_user: u, ssh_key: /k, storage_path: '{out.as_posix()}', "
            "threads: 2, min_free_space_gb: 1}\n")
    c = httpx.Client(base_url=base, timeout=60)
    r = c.post("/api/auth/login", json={"username": "operator", "password": "pw-operator-live-1"})
    r.raise_for_status()
    h = {"X-CSRF-Token": r.json()["csrf_token"]}
    job = c.post("/api/jobs", json={"name": "live-kinescope", "config_yaml": yaml}, headers=h)
    job.raise_for_status()
    jid, token = job.json()["id"], job.json()["enrollment_tokens"]["live-agent"]
    cfg_job = job.json()
    print(f"задание #{jid}: диапазон [{lo}, {hi}], url_template по умолчанию http://kinescope.io/{{id}}, политика open_streams, ≤{a.max_height}p")

    state = Path(tempfile.mkdtemp())
    runner = AgentRunner(AgentConfig(coordinator_url=base, name="live-agent", state_dir=state / "state", storage_path=out,
                                     enroll_token=token, heartbeat_override=1.0, poll_idle_s=0.5, flush_interval_s=1.0),
                         CoordinatorClient(base, max_wait=10))
    await runner.start()
    assert runner.client.signing_key is not None, "агент должен подписывать сообщения"
    c.post(f"/api/jobs/{jid}/start", headers=h).raise_for_status()

    t0, last = time.monotonic(), -1
    while time.monotonic() - t0 < a.timeout:
        j = c.get(f"/api/jobs/{jid}").json()
        done_bytes = sum(x.bytes_done for x in runner._active_downloads())
        if int(done_bytes / 1e7) != last:
            last = int(done_bytes / 1e7)
            print(f"  состояние {j['state']}, загружается {done_bytes / 1e6:.0f} МБ", flush=True)
        if j["state"] in ("completed", "failed", "stopped"):
            break
        await asyncio.sleep(2)
    items = c.get(f"/api/jobs/{jid}/items", params={"limit": 100}).json()["items"]
    print("\nрезультаты (из API координатора):")
    for it in items:
        print(f"  {it['id']}: {it['status']:<14} {it['reason_code'] or '':<28} http={it['http_status']} {it['title'] or ''}"[:140])
    completed = [i for i in items if i["status"] == "completed"]
    ok = j["state"] == "completed" and len(items) == hi - lo + 1 and len(completed) >= 1
    for it in completed:
        p = Path(it["local_path"])
        sig = p.read_bytes()[4:8] if p.exists() else b""
        sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() and p.stat().st_size < 600e6 else None
        print(f"\nфайл {p}: {p.stat().st_size / 1e6:.1f} МБ, сигнатура ftyp: {sig == b'ftyp'}, "
              f"SHA-256 совпадает с отчётом агента: {sha == it['checksum']}")
        ok &= sig == b"ftyp" and sha == it["checksum"]
    events = c.get(f"/api/jobs/{jid}/events", params={"limit": 50}).json()
    rejected = [e for e in events if e["op"] == "agent.signature_rejected"]
    print(f"\nотклонённых подписей: {len(rejected)}; состояние задания: {j['state']}; статусы: {j['stats']['by_status']}")
    await runner.shutdown(timeout=10)
    server.should_exit = True
    print("\nИТОГ:", "ПРОЙДЕНО" if ok and not rejected else "ЕСТЬ ПРОБЛЕМЫ")
    return 0 if ok and not rejected else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", type=int, default=200673499)
    ap.add_argument("--around", type=int, default=2, help="сколько соседних ID проверить по каждую сторону (по умолчанию 2)")
    ap.add_argument("--max-height", type=int, default=360)
    ap.add_argument("--rps", type=float, default=1.0)
    ap.add_argument("--out", default="live-system")
    ap.add_argument("--timeout", type=int, default=2400)
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
