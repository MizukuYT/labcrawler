"""Квоты на задания и пользователей (раздел 24).

Квота пользователя (`user_quotas`; значение по умолчанию — `app_settings['default_quota']`; пусто = без ограничения):
  max_active_jobs      — число не завершённых заданий (created/validating/running/pausing/paused/stopping);
  max_running_jobs     — одновременно выполняющихся заданий (проверяется при запуске и возобновлении);
  max_ids_per_job      — размер диапазона одного задания (для открытого диапазона нужен предел max_id/stop_after_ids);
  max_servers_per_job  — серверов в одном задании;
  max_total_bytes      — суммарно скачано всеми заданиями пользователя (при превышении задания останавливаются).
Квоты самого задания (`job.limits.max_total_bytes/max_files`) останавливают его с причиной `quota_bytes`/`quota_files`.
Нарушение: HTTP 403, событие `quota.denied`, запись в аудите.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.models import AppSetting, UserQuota
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.jobs import QuotaExceeded

FIELDS = ("max_active_jobs", "max_running_jobs", "max_ids_per_job", "max_servers_per_job", "max_total_bytes")
OPEN_STATES = tuple(x.value for x in JobState if x.value not in ("completed", "stopped", "failed"))
RUNNING_STATES = (JobState.running.value, JobState.validating.value, JobState.pausing.value)


def default_quota(s: Session) -> dict:
    row = s.get(AppSetting, "default_quota")
    return {k: v for k, v in ((row.value if row else {}) or {}).items() if k in FIELDS and v is not None}


def set_default_quota(s: Session, values: dict) -> dict:
    clean = {k: values.get(k) for k in FIELDS if values.get(k) is not None}
    row = s.get(AppSetting, "default_quota")
    if row is None:
        s.add(AppSetting(key="default_quota", value=clean))
    else:
        row.value = clean
    return clean


def effective_quota(s: Session, user_id: int) -> dict:
    """Индивидуальные значения перекрывают умолчание; None/отсутствует — без ограничения."""
    q = dict(default_quota(s))
    row = s.get(UserQuota, user_id)
    if row is not None:
        for k in FIELDS:
            v = getattr(row, k)
            if v is not None:
                q[k] = v
    return q


def usage(s: Session, user_id: int) -> dict:
    base = [m.Job.created_by == user_id]
    active = s.scalar(select(func.count()).select_from(m.Job).where(*base, m.Job.state.in_(OPEN_STATES))) or 0
    running = s.scalar(select(func.count()).select_from(m.Job).where(*base, m.Job.state.in_(RUNNING_STATES))) or 0
    used = s.scalar(
        select(func.coalesce(func.sum(m.FileRec.size), 0)).select_from(m.FileRec)
        .join(m.Download, m.Download.id == m.FileRec.download_id).join(m.Item, m.Item.id == m.Download.item_id)
        .join(m.Job, m.Job.id == m.Item.job_id).where(*base, m.FileRec.dedup_of.is_(None), m.FileRec.deleted_at.is_(None))) or 0
    return {"active_jobs": active, "running_jobs": running, "total_bytes": int(used)}


def set_user_quota(s: Session, user_id: int, values: dict) -> UserQuota:
    row = s.get(UserQuota, user_id)
    if row is None:
        row = UserQuota(user_id=user_id)
        s.add(row)
    for k in FIELDS:
        if k in values:
            v = values[k]
            if v is not None and v < 0:
                raise ValueError(f"{k} должно быть >= 0")
            setattr(row, k, v)
    s.flush()
    return row


def _deny(s: Session, user, what: str, message: str) -> None:
    emit_event(s, level="WARNING", op="quota.denied", result="denied", error_code=what, message=message)
    audit(s, user=user, action="quota.denied", details={"quota": what, "message": message})
    s.commit()          # событие сохраняется, даже когда запрос отклонён
    raise QuotaExceeded(message)


def check_create(s: Session, user, cfg: JobConfig) -> None:
    """Проверка квот при создании задания."""
    uid = getattr(user, "id", None)
    if uid is None:
        return
    q = effective_quota(s, uid)
    if not q:
        return
    u = usage(s, uid)
    if q.get("max_active_jobs") is not None and u["active_jobs"] >= q["max_active_jobs"]:
        _deny(s, user, "max_active_jobs", f"квота: не более {q['max_active_jobs']} незавершённых заданий")
    if q.get("max_servers_per_job") is not None and len(cfg.servers) > q["max_servers_per_job"]:
        _deny(s, user, "max_servers_per_job", f"квота: не более {q['max_servers_per_job']} серверов в задании")
    if q.get("max_ids_per_job") is not None:
        r, jc = cfg.job.range, cfg.job
        end = r.end
        for lim in (jc.max_id, None if jc.stop_after_ids is None else r.start + jc.stop_after_ids - 1):
            if lim is not None:
                end = lim if end is None else min(end, lim)
        if end is None:
            _deny(s, user, "max_ids_per_job", "квота: для открытого диапазона задайте max_id или stop_after_ids")
        if end - r.start + 1 > q["max_ids_per_job"]:
            _deny(s, user, "max_ids_per_job", f"квота: диапазон больше {q['max_ids_per_job']} идентификаторов")
    if q.get("max_total_bytes") is not None and u["total_bytes"] >= q["max_total_bytes"]:
        _deny(s, user, "max_total_bytes", "квота: исчерпан объём скачанных данных")


def check_start(s: Session, user, job: m.Job) -> None:
    """Проверка квот при запуске/возобновлении."""
    uid = job.created_by
    if uid is None:
        return
    q = effective_quota(s, uid)
    if not q:
        return
    u = usage(s, uid)
    if q.get("max_running_jobs") is not None and u["running_jobs"] >= q["max_running_jobs"]:
        _deny(s, user, "max_running_jobs", f"квота: не более {q['max_running_jobs']} одновременно выполняющихся заданий")
    if q.get("max_total_bytes") is not None and u["total_bytes"] >= q["max_total_bytes"]:
        _deny(s, user, "max_total_bytes", "квота: исчерпан объём скачанных данных")


def enforce_running(s: Session) -> list[tuple[int, str]]:
    """Фоновая проверка: задания, превысившие свои квоты или квоту владельца по объёму, останавливаются."""
    from lc_coordinator.services import jobs as jobsvc

    out: list[tuple[int, str]] = []
    for job in s.scalars(select(m.Job).where(m.Job.state == JobState.running.value)):
        reason = None
        lim = (job.config.get("job", {}) or {}).get("limits") or {}
        if lim.get("max_total_bytes") or lim.get("max_files"):
            files, size = s.execute(
                select(func.count(), func.coalesce(func.sum(m.FileRec.size), 0)).select_from(m.FileRec)
                .join(m.Download, m.Download.id == m.FileRec.download_id).join(m.Item, m.Item.id == m.Download.item_id)
                .where(m.Item.job_id == job.id, m.FileRec.dedup_of.is_(None))).one()
            if lim.get("max_total_bytes") and size >= lim["max_total_bytes"]:
                reason = "quota_bytes"
            elif lim.get("max_files") and files >= lim["max_files"]:
                reason = "quota_files"
        if reason is None and job.created_by is not None:
            uq = effective_quota(s, job.created_by).get("max_total_bytes")
            if uq is not None and usage(s, job.created_by)["total_bytes"] >= uq:
                reason = "quota_user_bytes"
        if reason:
            emit_event(s, level="WARNING", op="quota.exceeded", job_id=job.id, result=reason, error_code=reason,
                       message=f"задание {job.id} остановлено: превышена квота ({reason})")
            jobsvc.stop(s, job.id, None, None, reason=reason)
            out.append((job.id, reason))
    return out
