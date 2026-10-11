"""Распределённая трассировка (раздел 24): идентификаторы W3C Trace Context и компактные спаны.

Один трейс = жизненный цикл одного арендованного блока: lease -> проверки/загрузки на агенте -> progress -> complete.
Заголовок `traceparent` переносит контекст между агентом и координатором; спаны агента отправляются вместе с
progress/complete/fail и сохраняются координатором рядом со спанами его собственной обработки запросов.
"""
from __future__ import annotations

import re
import secrets as pysecrets
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

_TP = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ZERO32, _ZERO16 = "0" * 32, "0" * 16


def new_trace_id() -> str:
    return pysecrets.token_hex(16)


def new_span_id() -> str:
    return pysecrets.token_hex(8)


def format_traceparent(trace_id: str, span_id: str, sampled: bool = True) -> str:
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}"


def parse_traceparent(value: str | None) -> tuple[str, str, bool] | None:
    """(trace_id, span_id, sampled) либо None для отсутствующего/некорректного заголовка."""
    if not value:
        return None
    m = _TP.match(value.strip().lower())
    if not m or m.group(1) == _ZERO32 or m.group(2) == _ZERO16:
        return None
    return m.group(1), m.group(2), bool(int(m.group(3), 16) & 1)


def utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat()


@dataclass
class Span:
    trace_id: str
    name: str
    service: str
    span_id: str = field(default_factory=new_span_id)
    parent_id: str | None = None
    start: float = field(default_factory=time.time)
    duration_ms: float | None = None
    status: str = "ok"
    attrs: dict[str, Any] = field(default_factory=dict)
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def finish(self, status: str | None = None) -> "Span":
        if self.duration_ms is None:
            self.duration_ms = round((time.perf_counter() - self._t0) * 1000, 3)
        if status:
            self.status = status
        return self

    def traceparent(self) -> str:
        return format_traceparent(self.trace_id, self.span_id)

    def to_dict(self) -> dict[str, Any]:
        return {"trace_id": self.trace_id, "span_id": self.span_id, "parent_id": self.parent_id, "name": self.name,
                "service": self.service, "start": utc_iso(self.start), "duration_ms": self.duration_ms,
                "status": self.status, "attrs": self.attrs}


class SpanBuffer:
    """Ограниченный буфер спанов агента: при переполнении самые старые отбрасываются (трассировка — не критична)."""

    def __init__(self, max_size: int = 2000):
        self._q: deque[dict[str, Any]] = deque(maxlen=max_size)

    def add(self, span: Span | dict[str, Any]) -> None:
        self._q.append(span.to_dict() if isinstance(span, Span) else span)

    @contextmanager
    def span(self, trace_id: str, name: str, service: str, parent_id: str | None = None, **attrs: Any) -> Iterator[Span]:
        sp = Span(trace_id, name, service, parent_id=parent_id, attrs=dict(attrs))
        try:
            yield sp
        except BaseException:
            sp.finish("error")
            self.add(sp)
            raise
        else:
            sp.finish()
            self.add(sp)

    def drain(self, trace_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Забрать до `limit` спанов (всех либо одного трейса)."""
        out: list[dict[str, Any]] = []
        keep: deque[dict[str, Any]] = deque(maxlen=self._q.maxlen)
        for sp in self._q:
            if len(out) < limit and (trace_id is None or sp["trace_id"] == trace_id):
                out.append(sp)
            else:
                keep.append(sp)
        self._q = keep
        return out

    def __len__(self) -> int:
        return len(self._q)
