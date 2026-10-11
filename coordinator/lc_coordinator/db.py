"""Подключение к БД."""
from __future__ import annotations

import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

DEFAULT_URL = "postgresql+psycopg://lc:lc@localhost:5433/lc_test"

_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None


def database_url() -> str:
    """Строка подключения: DATABASE_URL_FILE (секрет в файле) > DATABASE_URL > TEST_DATABASE_URL."""
    f = os.environ.get("DATABASE_URL_FILE")
    if f and os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            return fh.read().strip()
    return os.environ.get("DATABASE_URL") or os.environ.get("TEST_DATABASE_URL") or DEFAULT_URL


def init_db(url: str | None = None) -> Engine:
    global _engine, _Session
    _engine = create_engine(url or database_url(), pool_pre_ping=True, pool_size=20, max_overflow=20)
    _Session = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_engine() -> Engine:
    return _engine or init_db()


@contextmanager
def session_scope():
    """Транзакция: commit при успехе, rollback при исключении."""
    get_engine()
    assert _Session is not None
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_session():
    """FastAPI-зависимость."""
    with session_scope() as s:
        yield s
