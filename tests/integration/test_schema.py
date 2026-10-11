from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from lc_coordinator import models as m
from tests.conftest import reset_schema

TABLES = {"users", "roles", "user_roles", "workers", "worker_metrics", "jobs", "job_workers",
          "range_chunks", "items", "media_metadata", "downloads", "files", "events", "audit_log"}


def alembic_cfg(url):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_migration_creates_all_14_tables(pg_url):
    reset_schema(pg_url)
    command.upgrade(alembic_cfg(pg_url), "head")
    eng = create_engine(pg_url)
    assert TABLES <= set(inspect(eng).get_table_names())
    # цикл вниз-вверх
    command.downgrade(alembic_cfg(pg_url), "base")
    assert not (TABLES & set(inspect(eng).get_table_names()))
    command.upgrade(alembic_cfg(pg_url), "head")
    assert TABLES <= set(inspect(eng).get_table_names())


def test_chunk_fields_match_spec(engine):
    cols = {c["name"] for c in inspect(engine).get_columns("range_chunks")}
    assert {"id", "job_id", "range_start", "range_end", "next_id", "status", "leased_by",
            "lease_expires_at", "attempt", "created_at", "updated_at"} <= cols


def mkjob(s):
    j = m.Job(config={}, range_start=0, range_end=100, next_start=0)
    s.add(j)
    s.flush()
    return j


def test_items_unique(db_session):
    j = mkjob(db_session)
    db_session.add(m.Item(job_id=j.id, external_id=5))
    db_session.flush()
    db_session.add(m.Item(job_id=j.id, external_id=5))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_chunks_unique(db_session):
    j = mkjob(db_session)
    db_session.add(m.RangeChunk(job_id=j.id, range_start=0, range_end=9, next_id=0))
    db_session.flush()
    db_session.add(m.RangeChunk(job_id=j.id, range_start=0, range_end=9, next_id=0))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_files_unique(db_session):
    j = mkjob(db_session)
    it = m.Item(job_id=j.id, external_id=1)
    db_session.add(it)
    db_session.flush()
    d = m.Download(item_id=it.id)
    db_session.add(d)
    db_session.flush()
    db_session.add(m.FileRec(download_id=d.id, storage_path="/a/b"))
    db_session.flush()
    db_session.add(m.FileRec(download_id=d.id, storage_path="/a/b"))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_bigint_external_id(db_session):
    j = mkjob(db_session)
    db_session.add(m.Item(job_id=j.id, external_id=2**63 - 1))
    db_session.flush()


def test_bad_status_rejected(db_session):
    j = mkjob(db_session)
    db_session.add(m.Item(job_id=j.id, external_id=1, status="bogus"))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_timestamps_are_timezone_aware_utc(db_session):
    j = mkjob(db_session)
    db_session.refresh(j)
    assert j.created_at.tzinfo is not None
    r = db_session.execute(text("select data_type from information_schema.columns "
                                "where table_name='jobs' and column_name='created_at'")).scalar()
    assert r == "timestamp with time zone"
