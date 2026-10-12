"""Динамические блоки и аренда (разделы 6.1, 6.2, 10, 16).

Гарантии:
- выдача атомарна: блок берётся `FOR UPDATE SKIP LOCKED`, курсор новых блоков двигается под блокировкой задания;
- блок получают повторно только после истечения аренды (reap/«угон» просроченного);
- fencing: любое изменение блока требует совпадения (leased_by, attempt) — устаревший агент получает StaleLease;
- время аренды считается только временем БД.
"""
from __future__ import annotations

import random
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from lc_common.chunks import next_chunk
from lc_common.ranges import IdRange
from lc_common.schemas import LeasedChunk
from lc_common.tracing import new_trace_id
from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.services import adaptive
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services.audit import emit_event
from lc_coordinator.services.desired import compute_desired

MAX_CHUNK_ATTEMPTS = 5
NO_PENALTY = {"cancelled", "shutdown", "released"}


class StaleLease(Exception):
    """Блок уже выдан другому агенту/попытке либо не принадлежит этому агенту."""


class LeaseDenied(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def db_now(s: Session) -> datetime:
    return s.scalar(select(func.clock_timestamp()))


CONFIRMED = ("completed", "not_found", "forbidden", "skipped")   # окончательные результаты: повторная обработка не нужна


def _to_lease(s: Session, ch: m.RangeChunk, job: m.Job, w: m.Worker) -> LeasedChunk:
    done_ids = None
    if ch.attempt > 1:
        # повторная выдача (отказ агента): ID, уже подтверждённые от прежнего владельца, обрабатывать заново не нужно —
        # иначе материал будет скачан на второй сервер (дубль файла)
        done_ids = list(s.scalars(select(m.Item.external_id).where(
            m.Item.job_id == ch.job_id, m.Item.external_id >= ch.next_id, m.Item.external_id <= ch.range_end,
            m.Item.status.in_(CONFIRMED))))
    return LeasedChunk(
        chunk_id=ch.id, job_id=ch.job_id, range_start=ch.range_start, range_end=ch.range_end, next_id=ch.next_id,
        attempt=ch.attempt, leased_at=ch.leased_at, lease_expires_at=ch.lease_expires_at, retry_ids=ch.retry_ids,
        trace_id=ch.trace_id, done_ids=done_ids, desired=compute_desired(s, job, w),
    )


def _claim(ch: m.RangeChunk, w: m.Worker, now: datetime, lease_s: int, bump_attempt: bool,
           trace_sample: float = 1.0) -> None:
    ch.status, ch.leased_by = "leased", w.id
    ch.trace_id = new_trace_id() if (trace_sample >= 1.0 or random.random() < trace_sample) else None   # трейс на аренду
    ch.leased_at, ch.lease_expires_at = now, now + timedelta(seconds=lease_s)
    if bump_attempt:
        ch.attempt += 1


def lease(s: Session, worker_id: uuid.UUID, now: datetime | None = None,
          gate: Callable[[m.Worker], None] | None = None, trace_sample: float = 1.0) -> LeasedChunk | None:
    """Выдать воркеру следующий блок. gate(worker) может бросить LeaseDenied (балансировщик)."""
    w = s.get(m.Worker, worker_id)
    if w is None or w.status == "disabled":
        raise LeaseDenied("worker_disabled")
    now = now or db_now(s)
    if gate:
        gate(w)
    job_ids = s.scalars(
        select(m.Job.id).join(m.JobWorker, m.JobWorker.job_id == m.Job.id).where(
            m.JobWorker.worker_id == worker_id, m.JobWorker.enabled.is_(True),
            m.Job.state == JobState.running.value).order_by(m.Job.id)
    ).all()
    for jid in job_ids:
        job = jobsvc.get_job(s, jid, lock=True)  # сериализует выдачу в пределах задания
        if job.state != JobState.running.value:
            continue
        # 1. вернувшиеся в очередь блоки и блоки с истёкшей арендой
        ch = s.scalars(
            select(m.RangeChunk).where(
                m.RangeChunk.job_id == jid,
                or_(m.RangeChunk.status == "queued",
                    (m.RangeChunk.status == "leased") & (m.RangeChunk.lease_expires_at < now)),
            ).order_by(m.RangeChunk.range_start).limit(1).with_for_update(skip_locked=True)
        ).first()
        if ch is not None:
            stolen = ch.status == "leased"
            if stolen:
                emit_event(s, level="WARNING", op="lease.expired", job_id=jid, chunk_id=ch.id, worker_id=ch.leased_by,
                           message=f"аренда блока {ch.id} истекла, передаём {w.name}", result="reassigned")
            _claim(ch, w, now, job.lease_seconds, bump_attempt=True if stolen else False, trace_sample=trace_sample)
            if not stolen:
                ch.attempt = max(ch.attempt, 1)
            s.flush()
            return _to_lease(s, ch, job, w)
        # 2. новый блок от курсора
        rng = IdRange(job.range_start, job.range_end)
        nxt = next_chunk(rng, adaptive.chunk_size_for(s, job, w), job.next_start - 1)
        if nxt is not None and not _limit_reached(s, job, nxt[0]):
            ch = m.RangeChunk(job_id=jid, range_start=nxt[0], range_end=nxt[1], next_id=nxt[0], attempt=1)
            s.add(ch)
            _claim(ch, w, now, job.lease_seconds, bump_attempt=False, trace_sample=trace_sample)
            job.next_start = nxt[1] + 1
            s.flush()
            return _to_lease(s, ch, job, w)
        maybe_finish(s, job, now)
    return None


def _limit_reached(s: Session, job: m.Job, next_start: int) -> bool:
    """Явный предел для бесконечного диапазона (max_id / stop_after_ids)."""
    jc = job.config.get("job", {})
    if jc.get("max_id") is not None and next_start > jc["max_id"]:
        return True
    if jc.get("stop_after_ids") is not None and next_start - job.range_start >= jc["stop_after_ids"]:
        return True
    return False


def maybe_finish(s: Session, job: m.Job, now: datetime | None = None) -> bool:
    """Завершить задание, когда выданы все блоки и нет незавершённых."""
    if job.state != JobState.running.value:
        return False
    jc = job.config.get("job", {})
    exhausted = (job.range_end is not None and job.next_start > job.range_end) or _limit_reached(s, job, job.next_start)
    if not exhausted:
        return False
    open_chunks = s.scalar(select(func.count()).select_from(m.RangeChunk).where(
        m.RangeChunk.job_id == job.id, m.RangeChunk.status.in_(("queued", "leased")))) or 0
    if open_chunks:
        return False
    reason = "range_completed" if (job.range_end is not None and job.next_start > job.range_end) else \
        ("max_id_reached" if jc.get("max_id") is not None else "ids_limit")
    jobsvc.finish(s, job, reason)
    return True


# ------------------------------------------------------------- операции владельца аренды

def _lock_job_of_chunk(s: Session, chunk_id: int) -> None:
    """Порядок блокировок везде одинаков: сначала задание, потом блок (иначе возможна взаимоблокировка).
    Блокировка задания сериализует переходы pausing/stopping -> paused/stopped и завершение задания."""
    jid = s.scalar(select(m.RangeChunk.job_id).where(m.RangeChunk.id == chunk_id))
    if jid is not None:
        jobsvc.get_job(s, jid, lock=True)


def _owned(s: Session, chunk_id: int, worker_id: uuid.UUID, attempt: int, *, allow_done: bool = False) -> m.RangeChunk:
    ch = s.scalars(select(m.RangeChunk).where(m.RangeChunk.id == chunk_id).with_for_update(key_share=True)
                   .execution_options(populate_existing=True)).first()
    if ch is None:
        raise StaleLease(f"блок {chunk_id} не найден")
    if ch.leased_by != worker_id or ch.attempt != attempt:
        raise StaleLease(f"блок {chunk_id} принадлежит другой аренде")
    if ch.status != "leased" and not (allow_done and ch.status == "done"):
        raise StaleLease(f"блок {chunk_id} не находится в аренде (status={ch.status})")
    return ch


def renew(s: Session, chunk_id: int, worker_id: uuid.UUID, attempt: int, now: datetime | None = None) -> datetime:
    ch = _owned(s, chunk_id, worker_id, attempt)
    job = s.get(m.Job, ch.job_id)
    ch.lease_expires_at = (now or db_now(s)) + timedelta(seconds=job.lease_seconds)
    s.flush()
    return ch.lease_expires_at


def checkpoint(s: Session, chunk_id: int, worker_id: uuid.UUID, attempt: int, next_id: int,
               now: datetime | None = None) -> m.RangeChunk:
    """Контрольная точка: next_id не убывает; заодно продлевает аренду."""
    ch = _owned(s, chunk_id, worker_id, attempt)
    if next_id < ch.range_start or next_id > ch.range_end + 1:
        raise ValueError(f"next_id={next_id} вне блока [{ch.range_start}, {ch.range_end}]")
    ch.next_id = max(ch.next_id, next_id)
    job = s.get(m.Job, ch.job_id)
    ch.lease_expires_at = (now or db_now(s)) + timedelta(seconds=job.lease_seconds)
    s.flush()
    return ch


def complete(s: Session, chunk_id: int, worker_id: uuid.UUID, attempt: int) -> m.RangeChunk:
    _lock_job_of_chunk(s, chunk_id)
    ch = _owned(s, chunk_id, worker_id, attempt, allow_done=True)  # повтор complete идемпотентен
    if ch.status == "done":
        return ch
    ch.status, ch.next_id, ch.lease_expires_at = "done", ch.range_end + 1, None
    s.flush()
    job = s.get(m.Job, ch.job_id)
    jobsvc.settle(s, job)
    maybe_finish(s, job)
    return ch


def fail(s: Session, chunk_id: int, worker_id: uuid.UUID, attempt: int, error_code: str = "agent_error",
         next_id: int | None = None, message: str = "") -> m.RangeChunk:
    """Агент возвращает блок: контрольная точка сохраняется, блок идёт в очередь (или failed после лимита)."""
    _lock_job_of_chunk(s, chunk_id)
    ch = _owned(s, chunk_id, worker_id, attempt, allow_done=True)
    if ch.status == "done":
        return ch
    if next_id is not None and ch.range_start <= next_id <= ch.range_end + 1:
        ch.next_id = max(ch.next_id, next_id)
    penalized = error_code not in NO_PENALTY
    ch.leased_by, ch.lease_expires_at = None, None
    ch.attempt += 1
    ch.status = "failed" if (penalized and ch.attempt > MAX_CHUNK_ATTEMPTS) else "queued"
    emit_event(s, level="WARNING" if penalized else "INFO", op="chunk.fail" if penalized else "chunk.released",
               job_id=ch.job_id, chunk_id=ch.id, worker_id=worker_id, error_code=error_code,
               message=message or f"блок {ch.id} возвращён ({error_code})", result=ch.status)
    s.flush()
    jobsvc.settle(s, s.get(m.Job, ch.job_id))
    return ch


def reap_expired(s: Session, now: datetime | None = None) -> int:
    """Просроченные аренды возвращаются в очередь (фоновая задача каждые ~5 с)."""
    now = now or db_now(s)
    job_ids = sorted(set(s.scalars(select(m.RangeChunk.job_id).where(
        m.RangeChunk.status == "leased", m.RangeChunk.lease_expires_at < now)).all()))
    total = 0
    for jid in job_ids:
        job = jobsvc.get_job(s, jid, lock=True)          # сначала задание, потом блоки
        rows = s.execute(
            update(m.RangeChunk)
            .where(m.RangeChunk.job_id == jid, m.RangeChunk.status == "leased", m.RangeChunk.lease_expires_at < now)
            .values(status="queued", leased_by=None, lease_expires_at=None, attempt=m.RangeChunk.attempt + 1)
            .returning(m.RangeChunk.id)
        ).all()
        for (cid,) in rows:
            emit_event(s, level="WARNING", op="lease.reaped", job_id=jid, chunk_id=cid, result="requeued",
                       message=f"аренда блока {cid} истекла, блок возвращён в очередь")
        total += len(rows)
        jobsvc.settle(s, job)
    return total
