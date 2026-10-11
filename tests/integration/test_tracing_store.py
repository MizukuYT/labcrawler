"""Хранилище трейсов: пакетная запись, фильтры по заданию/серверу/блоку выбирают трейсы целиком (раздел 24, п. 8)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from lc_common.tracing import new_span_id, new_trace_id, utc_iso
from lc_coordinator import db, models as m
from lc_coordinator.services import tracing as tr


def span(trace, name, service, parent=None, ms=10.0, off=0.0, status="ok", span_id=None, attrs=None):
    t0 = datetime.now(timezone.utc) + timedelta(milliseconds=off)
    return {"trace_id": trace, "span_id": span_id or new_span_id(), "parent_id": parent, "name": name, "service": service,
            "start": t0.isoformat(), "duration_ms": ms, "status": status, "attrs": attrs or {}}


@pytest.fixture()
def store(engine, pg_url):
    db.init_db(pg_url)
    return tr.TraceStore()


def test_store_validates_clips_and_deduplicates(engine, store):
    t = new_trace_id()
    bad = [{"trace_id": "xyz", "span_id": "1", "name": "n"}, {"trace_id": t, "span_id": new_span_id(), "name": ""},
           {"trace_id": "G" * 32, "span_id": new_span_id(), "name": "n"}]
    assert store.add_many(bad) == 0
    s1 = span(t, "ok", "coordinator", attrs={"k" * 100: "v" * 500, "n": 5, "nested": {"a": 1}})
    assert store.add(s1) and store.add(s1)                           # повтор того же спана безопасен
    assert store.flush() == 2
    with Session(engine) as s:
        rows = s.query(m.TraceSpan).all()
        assert len(rows) == 1                                          # (trace_id, span_id) уникальны
        attrs = rows[0].attrs
        assert len(attrs) == 3 and all(len(k) <= 48 for k in attrs)
        assert len(attrs["k" * 48]) == 200 and attrs["n"] == 5 and isinstance(attrs["nested"], str)     # значения урезаны/приведены к строке


def test_filters_select_whole_traces_not_only_matching_spans(engine, store):
    wid = uuid.uuid4()
    t1, t2 = new_trace_id(), new_trace_id()
    root1 = t1[:16]
    store.add(span(t1, "POST /lease", "coordinator", span_id=root1), job_id=7, chunk_id=5)           # только у корня есть job_id
    store.add(span(t1, "agent.chunk", "agent:w1", parent=root1, off=20, ms=500), worker_id=wid, chunk_id=5)
    store.add(span(t1, "agent.download", "agent:w1", parent=root1, off=40, status="error"), worker_id=wid, chunk_id=5)
    store.add(span(t2, "POST /lease", "coordinator", span_id=t2[:16]), job_id=8, chunk_id=9)
    store.flush()
    with Session(engine) as s:
        by_job = tr.list_traces(s, job_id=7)
        assert [x["trace_id"] for x in by_job] == [t1]
        x = by_job[0]
        assert x["spans"] == 3 and x["errors"] == 1 and x["services"] == ["agent:w1", "coordinator"]    # все спаны трейса, оба участника
        assert [y["trace_id"] for y in tr.list_traces(s, worker_id=wid)] == [t1]
        assert [y["trace_id"] for y in tr.list_traces(s, chunk_id=9)] == [t2]
        assert {y["trace_id"] for y in tr.list_traces(s)} == {t1, t2}
        assert tr.list_traces(s, job_id=999) == []


def test_tree_depth_offsets_and_totals(engine, store):
    t = new_trace_id()
    root = t[:16]
    child = new_span_id()
    store.add(span(t, "root", "coordinator", span_id=root, ms=5))
    store.add(span(t, "chunk", "agent:w1", parent=root, off=10, ms=300, span_id=child))
    store.add(span(t, "batch", "agent:w1", parent=child, off=50, ms=100))
    store.add(span(t, "orphan", "agent:w1", parent="f" * 16, off=60, ms=5))               # родитель неизвестен — корень
    store.flush()
    with Session(engine) as s:
        full = tr.get_trace(s, t)
    depth = {sp["name"]: sp["depth"] for sp in full["spans"]}
    assert depth == {"root": 0, "chunk": 1, "batch": 2, "orphan": 0}
    assert full["duration_ms"] >= 300 and all(sp["offset_ms"] >= 0 for sp in full["spans"])
    with Session(engine) as s2:
        assert tr.get_trace(s2, new_trace_id()) is None


def test_failed_flush_keeps_spans_for_retry(engine, store, monkeypatch):
    t = new_trace_id()
    store.add(span(t, "x", "coordinator"))
    import lc_coordinator.services.tracing as mod

    def boom():
        raise RuntimeError("БД недоступна")

    real = mod.session_scope
    monkeypatch.setattr(mod, "session_scope", boom)
    with pytest.raises(RuntimeError):
        store.flush()
    assert store.pending() == 1                                                         # ничего не потеряно
    monkeypatch.setattr(mod, "session_scope", real)
    assert store.flush() == 1


def test_buffer_is_bounded_and_prune_removes_old(engine, store):
    small = tr.TraceStore(max_buffer=5)
    t = new_trace_id()
    for i in range(12):
        small.add(span(t, f"s{i}", "svc"))
    assert small.pending() == 5 and small.dropped == 7
    old = datetime.now(timezone.utc) - timedelta(days=3)
    with Session(engine) as s:
        s.add(m.TraceSpan(trace_id=new_trace_id(), span_id=new_span_id(), name="old", service="x", started_at=old))
        s.commit()
        assert tr.prune(s) == 1
        s.commit()
        assert s.query(m.TraceSpan).count() == 0


def test_otlp_payload_shape():
    t = new_trace_id()
    rows = [{"trace_id": t, "span_id": new_span_id(), "parent_id": t[:16], "name": "n", "service": "agent:w1",
             "started_at": datetime.now(timezone.utc), "duration_ms": 12.5, "status": "error", "attrs": {"a": 1}}]
    p = tr.otlp_payload(rows)
    rs = p["resourceSpans"][0]
    assert rs["resource"]["attributes"][0]["value"]["stringValue"] == "agent:w1"
    sp = rs["scopeSpans"][0]["spans"][0]
    assert sp["traceId"] == t and sp["parentSpanId"] == t[:16] and sp["status"]["code"] == 2
    assert int(sp["endTimeUnixNano"]) - int(sp["startTimeUnixNano"]) == 12_500_000
