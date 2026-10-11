"""Распределённая трассировка на стороне координатора (раздел 24).

Спаны координатора (обработка запросов агентов) и спаны агентов (проверки, загрузки), полученные вместе с
progress/complete/fail, попадают в общий буфер и пакетно сохраняются в `trace_spans`. Буфер ограничен:
при перегрузке теряются самые старые спаны — трассировка не должна замедлять основную работу.
Дополнительно спаны можно отправлять во внешний коллектор OpenTelemetry (OTLP/HTTP, JSON).
"""
from __future__ import annotations

import threading
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_coordinator import models as m
from lc_coordinator.db import session_scope

log = get_logger(component="tracing")

_HEX = set("0123456789abcdef")


def _valid(span: dict[str, Any]) -> bool:
    t, sid = str(span.get("trace_id", "")), str(span.get("span_id", ""))
    return len(t) == 32 and len(sid) == 16 and set(t) <= _HEX and set(sid) <= _HEX and bool(span.get("name"))


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


class TraceStore:
    def __init__(self, max_buffer: int = 20000, otlp_endpoint: str | None = None):
        self._buf: deque[dict[str, Any]] = deque(maxlen=max_buffer)
        self._lock = threading.Lock()
        self.otlp_endpoint = otlp_endpoint
        self.dropped = 0

    def add(self, span: dict[str, Any], *, worker_id: uuid.UUID | None = None, job_id: int | None = None,
            chunk_id: int | None = None) -> bool:
        if not _valid(span):
            return False
        row = {
            "trace_id": span["trace_id"], "span_id": span["span_id"], "parent_id": span.get("parent_id") or None,
            "name": str(span["name"])[:96], "service": str(span.get("service") or "unknown")[:64],
            "worker_id": worker_id, "job_id": job_id, "chunk_id": chunk_id,
            "started_at": _dt(span.get("start")), "duration_ms": span.get("duration_ms"),
            "status": str(span.get("status") or "ok")[:16], "attrs": _clip(span.get("attrs")),
        }
        with self._lock:
            if len(self._buf) == self._buf.maxlen:
                self.dropped += 1
            self._buf.append(row)
        return True

    def add_many(self, spans: list[dict[str, Any]], **ctx: Any) -> int:
        return sum(1 for sp in spans[:500] if self.add(sp, **ctx))

    def pending(self) -> int:
        return len(self._buf)

    def flush(self) -> int:
        with self._lock:
            rows = list(self._buf)
            self._buf.clear()
        if not rows:
            return 0
        try:
            with session_scope() as s:
                for i in range(0, len(rows), 500):
                    s.execute(pg_insert(m.TraceSpan).values(rows[i:i + 500]).on_conflict_do_nothing(
                        constraint="uq_spans_trace_span"))
        except Exception:
            with self._lock:           # БД недоступна: вернуть в буфер (в пределах лимита)
                self._buf.extendleft(reversed(rows))
            raise
        if self.otlp_endpoint:
            self._export_otlp(rows)
        return len(rows)

    def _export_otlp(self, rows: list[dict[str, Any]]) -> None:
        try:
            httpx.post(self.otlp_endpoint, json=otlp_payload(rows), timeout=3.0)
        except httpx.HTTPError as e:
            log.warning("не удалось отправить спаны в OTLP", op="trace.export", error_code=type(e).__name__)


def _clip(attrs: Any) -> dict | None:
    if not isinstance(attrs, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in list(attrs.items())[:30]:
        out[str(k)[:48]] = v if isinstance(v, (int, float, bool)) or v is None else str(v)[:200]
    return out


def otlp_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Спаны в формате OTLP/HTTP JSON (resourceSpans)."""
    by_service: dict[str, list[dict]] = {}
    for r in rows:
        start = r["started_at"]
        start_ns = int(start.timestamp() * 1e9)
        end_ns = start_ns + int((r["duration_ms"] or 0) * 1e6)
        sp = {"traceId": r["trace_id"], "spanId": r["span_id"], "name": r["name"], "kind": 1,
              "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(end_ns),
              "status": {"code": 2 if r["status"] == "error" else 1},
              "attributes": [{"key": k, "value": {"stringValue": str(v)}} for k, v in (r["attrs"] or {}).items()]}
        if r["parent_id"]:
            sp["parentSpanId"] = r["parent_id"]
        by_service.setdefault(r["service"], []).append(sp)
    return {"resourceSpans": [
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
         "scopeSpans": [{"scope": {"name": "labcrawler"}, "spans": spans}]} for svc, spans in by_service.items()]}


# ---------------------------------------------------------------- чтение

def _span_out(r: m.TraceSpan) -> dict:
    return {"trace_id": r.trace_id, "span_id": r.span_id, "parent_id": r.parent_id, "name": r.name,
            "service": r.service, "worker_id": str(r.worker_id) if r.worker_id else None, "job_id": r.job_id,
            "chunk_id": r.chunk_id, "start": r.started_at, "duration_ms": r.duration_ms, "status": r.status,
            "attrs": r.attrs or {}}


def get_trace(s: Session, trace_id: str) -> dict | None:
    rows = s.scalars(select(m.TraceSpan).where(m.TraceSpan.trace_id == trace_id)
                     .order_by(m.TraceSpan.started_at, m.TraceSpan.id)).all()
    if not rows:
        return None
    spans = [_span_out(r) for r in rows]
    t0 = min(sp["start"] for sp in spans)
    t1 = max(sp["start"] + timedelta(milliseconds=sp["duration_ms"] or 0) for sp in spans)
    for sp in spans:
        sp["offset_ms"] = (sp["start"] - t0).total_seconds() * 1000
    ids = {sp["span_id"] for sp in spans}
    depth: dict[str, int] = {}

    def d(sp: dict, seen: int = 0) -> int:
        if sp["span_id"] in depth:
            return depth[sp["span_id"]]
        p = next((x for x in spans if x["span_id"] == sp["parent_id"]), None) if sp["parent_id"] in ids else None
        v = 0 if p is None or seen > 50 else d(p, seen + 1) + 1
        depth[sp["span_id"]] = v
        return v

    for sp in spans:
        sp["depth"] = d(sp)
    return {"trace_id": trace_id, "spans": spans, "started_at": t0, "duration_ms": (t1 - t0).total_seconds() * 1000,
            "services": sorted({sp["service"] for sp in spans}),
            "errors": sum(1 for sp in spans if sp["status"] == "error")}


def list_traces(s: Session, *, job_id: int | None = None, worker_id: uuid.UUID | None = None,
                chunk_id: int | None = None, limit: int = 50) -> list[dict]:
    cond = []
    if job_id is not None:
        cond.append(m.TraceSpan.job_id == job_id)
    if worker_id is not None:
        cond.append(m.TraceSpan.worker_id == worker_id)
    if chunk_id is not None:
        cond.append(m.TraceSpan.chunk_id == chunk_id)
    where = []
    if cond:    # фильтр выбирает ТРЕЙСЫ (по любому из спанов), а считаются все спаны выбранных трейсов
        where.append(m.TraceSpan.trace_id.in_(select(m.TraceSpan.trace_id).where(*cond)))
    stmt = (select(m.TraceSpan.trace_id, func.min(m.TraceSpan.started_at), func.count(), func.max(m.TraceSpan.job_id),
                   func.max(m.TraceSpan.chunk_id),
                   func.count().filter(m.TraceSpan.status == "error"),
                   func.array_agg(func.distinct(m.TraceSpan.service)))
            .where(*where).group_by(m.TraceSpan.trace_id).order_by(func.min(m.TraceSpan.started_at).desc())
            .limit(max(1, min(limit, 500))))
    return [{"trace_id": t, "started_at": t0, "spans": n, "job_id": j, "chunk_id": c, "errors": e,
             "services": sorted(sv or [])} for t, t0, n, j, c, e, sv in s.execute(stmt)]


def prune(s: Session, keep: timedelta = timedelta(hours=24)) -> int:
    cutoff = s.scalar(select(func.now())) - keep
    return s.execute(delete(m.TraceSpan).where(m.TraceSpan.started_at < cutoff)).rowcount
