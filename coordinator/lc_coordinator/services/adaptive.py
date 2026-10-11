"""Адаптивный размер блока (раздел 24): быстрый сервер получает крупные блоки, медленный — мелкие.

Скорость сервера — это число обработанных ID в секунду: смесь недавней истории завершённых блоков (надёжно, учитывает и
загрузки) и текущей скорости из heartbeat. Размер = скорость x целевая длительность блока (по умолчанию 20 с),
в пределах [min_size, max_size]. Холодный старт (нет данных) — обычный chunk_size. Так мало блоков остаётся «хвостом»
на медленном сервере, а у быстрого меньше накладных расходов на выдачу.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m

HISTORY = 5


def worker_rate(s: Session, job: m.Job, w: m.Worker) -> float | None:
    """ID/с этого сервера в этом задании либо None, если данных нет."""
    rows = s.execute(
        select(m.RangeChunk.range_start, m.RangeChunk.range_end, m.RangeChunk.leased_at, m.RangeChunk.updated_at)
        .where(m.RangeChunk.job_id == job.id, m.RangeChunk.leased_by == w.id, m.RangeChunk.status == "done",
               m.RangeChunk.leased_at.is_not(None), m.RangeChunk.retry_ids.is_(None))
        .order_by(m.RangeChunk.updated_at.desc()).limit(HISTORY)).all()
    ids = sum(r.range_end - r.range_start + 1 for r in rows)
    secs = sum(max(0.5, (r.updated_at - r.leased_at).total_seconds()) for r in rows)
    hist = ids / secs if rows and secs > 0 else None
    live = ((w.resources or {}).get("metrics") or {}).get("ids_per_s") or 0.0
    live = live if live > 0 else None
    if hist is not None and live is not None:
        return 0.5 * hist + 0.5 * live
    return hist if hist is not None else live


def chunk_size_for(s: Session, job: m.Job, w: m.Worker) -> int:
    ac = (job.config.get("job", {}) or {}).get("adaptive_chunks") or {}
    base = job.chunk_size
    if not ac.get("enabled"):
        return base
    rate = worker_rate(s, job, w)
    if not rate:
        return base
    lo = int(ac.get("min_size") or 1)
    hi = int(ac.get("max_size") or 4 * base)
    return max(lo, min(hi, int(round(rate * float(ac.get("target_seconds") or 20.0)))))
