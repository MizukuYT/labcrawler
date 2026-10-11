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
    eng = create_engine(url, isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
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
