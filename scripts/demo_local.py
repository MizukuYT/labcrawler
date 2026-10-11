"""Локальный стенд без Docker-контейнеров приложения: mock + координатор + N агентов в одном процессе.

Нужен только PostgreSQL (docker compose up -d postgres). Пароли тестовых пользователей пишутся в
secrets/demo-users.txt (каталог в .gitignore) и не выводятся на экран.

    python scripts/demo_local.py --agents 3 --ids 20000
"""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets as pysecrets
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import psycopg  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

PG_ADMIN = os.environ.get("PG_ADMIN_DSN", "postgresql://lc:lc@localhost:5433/lc_test")
DB_NAME = "lc_demo"
DB_URL = f"postgresql+psycopg://lc:lc@localhost:5433/{DB_NAME}"


def run_server(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    return server


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", type=int, default=3)
    ap.add_argument("--ids", type=int, default=20000)
    ap.add_argument("--chunk", type=int, default=500)
    ap.add_argument("--latency-ms", type=int, default=30)
    ap.add_argument("--file-mb", type=float, default=4.0)
    ap.add_argument("--slow-mbps", type=float, default=2.0, help="скорость отдачи файлов mock, МБ/с на файл")
    ap.add_argument("--coord-port", type=int, default=8080)
    ap.add_argument("--mock-port", type=int, default=9000)
    ap.add_argument("--data", default=str(ROOT / "demo-data"))
    ap.add_argument("--open-range", action="store_true")
    a = ap.parse_args()

    # --- БД
    with psycopg.connect(PG_ADMIN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {DB_NAME}")
    os.environ["DATABASE_URL"] = DB_URL
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", DB_URL)
    command.upgrade(cfg, "head")

    from lc_coordinator import db
    from lc_coordinator.app import create_app
    from lc_coordinator.config import JobConfig
    from lc_coordinator.security import Role, Settings, create_user
    from lc_coordinator.services import jobs as jobsvc

    db.init_db(DB_URL)
    pw = {r.name: pysecrets.token_urlsafe(9) for r in Role}
    with Session(db.get_engine()) as s:
        for r in Role:
            create_user(s, r.name, pw[r.name], r)
        s.commit()
    sec = ROOT / "secrets"
    sec.mkdir(exist_ok=True)
    (sec / "demo-users.txt").write_text("\n".join(f"{k}: {v}" for k, v in pw.items()) + "\n", encoding="utf-8")

    # --- mock
    from lc_mock.server import app as mock_app

    run_server(mock_app, a.mock_port)
    mock = f"http://127.0.0.1:{a.mock_port}"
    httpx.post(f"{mock}/_admin/config", json={
        "file_size": int(a.file_mb * 1024 * 1024), "latency_ms": a.latency_ms, "slow_bps": int(a.slow_mbps * 1024 * 1024)})

    # --- задание
    data = Path(a.data)
    threads = [2, 4, 8, 4, 2, 6, 3, 5][: a.agents]
    servers = "".join(
        f"  - {{name: worker-{i + 1:02d}, host: 10.0.0.{i + 1}, ssh_user: downloader, ssh_key: /run/secrets/worker-{i + 1:02d}-key, "
        f"threads: {t}, min_free_space_gb: 1, storage_path: '{(data / f'worker-{i + 1:02d}' / 'storage').resolve()}'}}\n"
        for i, t in enumerate(threads))
    rng = "{from: 0}" if a.open_range else f"{{from: 0, to: {a.ids}}}"
    yaml = (f"job:\n  range: {rng}\n  chunk_size: {a.chunk}\n  lease_seconds: 30\n  global_rate_limit_rps: 400\n"
            f"  url_template: \"{mock}/{{id}}\"\n  allowed_hosts: [127.0.0.1]\n  retry_base_delay_seconds: 0.1\n"
            f"servers:\n{servers}")
    with Session(db.get_engine()) as s:
        job, tokens = jobsvc.create_job(s, JobConfig.load_yaml(yaml), user=None, name="demo")
        s.commit()
        jid = job.id

    # --- координатор
    app = create_app(Settings(session_secret=pysecrets.token_urlsafe(32), secure_cookies=False), fast_s=2, alerts_s=5)
    run_server(app, a.coord_port)
    url = f"http://127.0.0.1:{a.coord_port}"

    # --- агенты
    from lc_agent.client import CoordinatorClient
    from lc_agent.config import AgentConfig
    from lc_agent.runner import AgentRunner

    runners = []
    for name, tok in tokens.items():
        st = data / name
        cfg_a = AgentConfig(coordinator_url=url, name=name, state_dir=st / "state", storage_path=(st / "storage").resolve(),
                            enroll_token=tok, heartbeat_override=2.0, poll_idle_s=0.3, flush_interval_s=1.0)
        r = AgentRunner(cfg_a, CoordinatorClient(url, max_wait=10))
        await r.start()
        runners.append(r)
    with Session(db.get_engine()) as s:
        jobsvc.start(s, jid)
        s.commit()
    print(f"\nКоординатор: {url}   mock: {mock}   задание #{jid}\nПользователи и пароли: {sec / 'demo-users.txt'}\nCtrl+C — выход", flush=True)
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for r in runners:
            await r.shutdown(timeout=5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
