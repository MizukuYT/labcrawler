"""Условия завершения заданий (раздел 10).

Задание завершается, только если: пользователь остановил; достигнут явный предел (max_id / число ID);
вышло время; сработало (по умолчанию ВЫКЛЮЧЕННОЕ) условие N подряд отсутствующих ID; нет работоспособных серверов;
критическая ошибка конфигурации. Пропуски не доказывают отсутствие материалов с большими ID, поэтому
условие по пропускам включается только явно.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import leasing
from lc_coordinator.services.audit import emit_event

# Пока хоть один сервер подавал признаки жизни за это время (и после запуска координатора прошло столько же), задание не считается брошенным.
# 5 минут: перезапуск координатора, обновление агентов или просадка виртуальных машин не должны проваливать многочасовое задание.
NO_WORKERS_GRACE = timedelta(minutes=5)

# причина -> (завершить как completed | как failed)
FAIL_REASONS = {"no_healthy_workers", "config_error"}


def consecutive_missing_run(s: Session, job: m.Job) -> int:
    """Длина хвоста подряд отсутствующих ID в непрерывно обработанном префиксе диапазона."""
    first_open = s.scalar(select(func.min(m.RangeChunk.range_start)).where(
        m.RangeChunk.job_id == job.id, m.RangeChunk.status != "done"))
    done_upto = (first_open - 1) if first_open is not None else job.next_start - 1
    if done_upto < job.range_start:
        return 0
    last_present = s.scalar(select(func.max(m.Item.external_id)).where(
        m.Item.job_id == job.id, m.Item.external_id <= done_upto,
        m.Item.status.notin_(("not_found", "pending", "checking"))))
    base = (job.range_start - 1) if last_present is None else last_present
    return max(0, done_upto - base)


def evaluate(s: Session, job: m.Job, now: datetime, boot_time: datetime) -> str | None:
    jc = job.config.get("job", {})
    if jc.get("stop_after_seconds") and job.started_at and (now - job.started_at).total_seconds() >= jc["stop_after_seconds"]:
        return "time_limit"
    n = jc.get("stop_on_consecutive_missing")
    if n and consecutive_missing_run(s, job) >= n:
        return "consecutive_missing"
    try:
        JobConfig.model_validate(job.config)
    except Exception:  # noqa: BLE001
        return "config_error"
    if job.started_at and now - job.started_at > NO_WORKERS_GRACE and now - boot_time > NO_WORKERS_GRACE:
        alive = s.scalar(
            select(func.count()).select_from(m.JobWorker).join(m.Worker, m.Worker.id == m.JobWorker.worker_id)
            .where(m.JobWorker.job_id == job.id, m.JobWorker.enabled.is_(True), m.Worker.status != "disabled",
                   m.Worker.last_heartbeat_at > now - NO_WORKERS_GRACE)) or 0
        if alive == 0:
            return "no_healthy_workers"
    return None


def apply(s: Session, now: datetime, boot_time: datetime) -> int:
    """Проверить все работающие задания; вернуть число завершённых."""
    n = 0
    for job in s.scalars(select(m.Job).where(m.Job.state == JobState.running.value).with_for_update(skip_locked=True)):
        reason = evaluate(s, job, now, boot_time)
        if reason is None:
            continue
        emit_event(s, level="WARNING", op="job.stop_condition", job_id=job.id, result=reason, error_code=reason,
                   message=f"сработало условие остановки: {reason}")
        if reason in FAIL_REASONS:
            jobsvc.fail_job(s, job, reason)
        else:
            jobsvc.finish(s, job, reason)
        n += 1
    return n


def recover_on_startup(s: Session) -> dict:
    """Состояние хранится только в БД: после рестарта возвращаем просроченные блоки и достраиваем переходы."""
    stats = {"reaped": leasing.reap_expired(s), "validated": 0, "settled": 0}
    for job in s.scalars(select(m.Job).where(m.Job.state == JobState.validating.value)):
        jobsvc._go(s, job, "validated")      # падение посреди validating: конфигурация уже проверена при создании
        stats["validated"] += 1
    for job in s.scalars(select(m.Job).where(m.Job.state.in_((JobState.pausing.value, JobState.stopping.value)))):
        before = job.state
        jobsvc.settle(s, job)
        stats["settled"] += int(job.state != before)
    emit_event(s, op="coordinator.start", message="координатор запущен, состояние восстановлено из БД", result="ok",
               data=stats)
    return stats
