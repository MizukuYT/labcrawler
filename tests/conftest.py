import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

os.environ.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://lc:lc@localhost:5433/lc_test")


@pytest.fixture(scope="session")
def pg_url() -> str:
    url = os.environ["TEST_DATABASE_URL"]
    try:
        with create_engine(url).connect() as c:
            c.execute(text("select 1"))
    except Exception as e:  # pragma: no cover
        pytest.skip(f"PostgreSQL недоступен ({e.__class__.__name__}); запустите `docker compose up -d postgres`")
    return url


def reset_schema(url: str) -> None:
    """Пересоздать схему. Перед этим закрываются чужие соединения с БД (остатки предыдущих тестов: фоновые циклы, потоки), иначе
    DROP SCHEMA ждёт их блокировок и даёт взаимоблокировку; при взаимоблокировке операция повторяется."""
    import time

    from sqlalchemy.exc import OperationalError

    eng = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        for attempt in range(6):
            try:
                with eng.connect() as c:
                    c.execute(text("select pg_terminate_backend(pid) from pg_stat_activity "
                                   "where datname = current_database() and pid <> pg_backend_pid()"))
                    c.execute(text("DROP SCHEMA public CASCADE"))
                    c.execute(text("CREATE SCHEMA public"))
                return
            except OperationalError as e:
                if attempt == 5 or "deadlock" not in str(e).lower():
                    raise
                time.sleep(0.5)
    finally:
        eng.dispose()


@pytest.fixture()
def engine(pg_url):
    """Чистая схема (через metadata.create_all) на каждый тест."""
    from lc_coordinator.models import Base

    reset_schema(pg_url)
    eng = create_engine(pg_url, pool_size=30, max_overflow=30)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def db_session(engine):
    with Session(engine) as s:
        yield s


PASSWORDS = {"viewer": "pw-viewer-123", "operator": "pw-operator-123", "administrator": "pw-admin-123"}


@pytest.fixture()
def lc_app(engine, pg_url):
    """Приложение координатора + пользователи трёх ролей (v/o/a)."""
    from lc_coordinator import db
    from lc_coordinator.app import create_app
    from lc_coordinator.security import Role, Settings, create_user

    db.init_db(pg_url)
    app = create_app(Settings(session_secret="test-secret", secure_cookies=True, balancer_ram_limit=100.0))
    with Session(engine) as s:
        for role in Role:
            create_user(s, role.name, PASSWORDS[role.name], role)
        s.commit()
    return app


@pytest.fixture()
def clients(lc_app):
    """{'viewer'|'operator'|'administrator': (TestClient, csrf_headers)}"""
    from fastapi.testclient import TestClient

    out = {}
    for role, pw in PASSWORDS.items():
        c = TestClient(lc_app, base_url="https://testserver")
        r = c.post("/api/auth/login", json={"username": role, "password": pw})
        assert r.status_code == 200, r.text
        out[role] = (c, {"X-CSRF-Token": r.json()["csrf_token"]})
    return out


JOB_YAML = """
job:
  range: {from: 0, to: 99}
  threads: 4
  chunk_size: 10
  global_rate_limit_rps: 20
  url_template: "http://mock.local/{id}"
servers:
  - {name: w1, host: 10.0.0.1, ssh_user: u, ssh_key: /run/secrets/k1, storage_path: /data, threads: 2}
  - {name: w2, host: 10.0.0.2, ssh_user: u, ssh_key: /run/secrets/k2, storage_path: /data, min_free_space_gb: 5}
"""


# --------------------------------------------------------------------- mock-сервис в фоне

import socket
import threading
import time as _time


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def mock_server():
    """Реальный uvicorn с mock-сервисом (нужен для проверки обрывов соединения и Range)."""
    import uvicorn

    from lc_mock.server import app as mock_app

    import asyncio

    port = _free_port()
    cfg = uvicorn.Config(mock_app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(cfg)

    def run():
        # Selector, а не Proactor: в Windows сброс соединения клиентом во время accept (WinError 64, тесты жёстко убивают
        # агентов) закрывает слушающий сокет Proactor, и все последующие тесты теряют mock
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(server.serve())
        finally:
            loop.close()

    th = threading.Thread(target=run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        _time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("mock не запустился")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    th.join(timeout=5)


@pytest.fixture()
def mock(mock_server):
    """URL mock-сервиса + сброс состояния до и после теста."""
    import httpx

    httpx.post(f"{mock_server}/_admin/reset")
    yield mock_server
    httpx.post(f"{mock_server}/_admin/reset")
