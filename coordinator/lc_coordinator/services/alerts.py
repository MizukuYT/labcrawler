"""Предупреждения (раздел 12). Каждое — событие уровня ALERT; открытое предупреждение не дублируется."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.services import forecast as forecastsvc
from lc_coordinator.services.audit import emit_event
from lc_coordinator.services.workers import COORDINATOR_VERSION, OFFLINE_GRACE, db_now

ALERT_CODES = (
    "worker_unreachable", "heartbeat_lost", "low_disk", "high_cpu_ram", "error_rate", "many_429",
    "job_stalled", "speed_drop", "agent_version_mismatch", "parse_error_rate", "disk_forecast",
)


def _is_open(s: Session, key: str) -> bool:
    last = s.scalars(
        select(m.Event).where(m.Event.op.in_(("alert.open", "alert.resolve")), m.Event.data["key"].astext == key)
        .order_by(m.Event.id.desc()).limit(1)).first()
    return bool(last and last.op == "alert.open")


def _set(s: Session, code: str, subject: str, active: bool, message: str, *, job_id=None, worker_id=None) -> bool:
    """Открывает/закрывает предупреждение; возвращает True, если состояние изменилось."""
    key = f"{code}:{subject}"
    is_open = _is_open(s, key)
    if active and not is_open:
        emit_event(s, level="ALERT", op="alert.open", message=message, job_id=job_id, worker_id=worker_id,
                   error_code=code, result="open", data={"key": key, "code": code, "subject": subject})
        return True
    if not active and is_open:
        emit_event(s, level="INFO", op="alert.resolve", message=f"снято: {message}", job_id=job_id,
                   worker_id=worker_id, error_code=code, result="resolved",
                   data={"key": key, "code": code, "subject": subject})
        return True
    return False


def set_unreachable(s: Session, w: m.Worker, unreachable: bool, detail: str = "") -> bool:
    """Предупреждение «сервер недоступен» (по результату SSH-проверки координатора)."""
    return _set(s, "worker_unreachable", w.name, unreachable, f"{w.name}: сервер недоступен по SSH {detail}".strip(),
                worker_id=w.id)


def open_alerts(s: Session) -> list[m.Event]:
    out = []
    keys = s.scalars(select(m.Event.data["key"].astext).where(m.Event.op == "alert.open").distinct()).all()
    for k in keys:
        last = s.scalars(select(m.Event).where(m.Event.op.in_(("alert.open", "alert.resolve")),
                                               m.Event.data["key"].astext == k).order_by(m.Event.id.desc()).limit(1)).first()
        if last and last.op == "alert.open":
            out.append(last)
    return sorted(out, key=lambda e: e.id, reverse=True)


def resolve_worker(s: Session, worker_id, name: str) -> int:
    """Закрывает все открытые предупреждения удаляемого сервера, чтобы они не зависли на панели."""
    closed = 0
    for e in open_alerts(s):
        d = e.data or {}
        same_worker = e.worker_id == worker_id or (
            d.get("subject") == name and e.error_code not in ("job_stalled", "parse_error_rate")
        )
        if not same_worker:
            continue
        emit_event(s, level="INFO", op="alert.resolve", message=f"снято (сервер удалён): {e.message}",
                   job_id=e.job_id, worker_id=worker_id, error_code=e.error_code, result="resolved",
                   data={"key": d.get("key"), "code": e.error_code, "subject": name})
        closed += 1
    return closed


def evaluate(s: Session, now: datetime | None = None) -> int:
    """Проверить все правила; вернуть число изменений (открытий/закрытий)."""
    now = now or db_now(s)
    changed = 0
    major = COORDINATOR_VERSION.split(".")[0]
    for w in s.scalars(select(m.Worker).where(m.Worker.status != "disabled")):
        res = w.resources or {}
        met = res.get("metrics", {}) or {}
        age = (now - w.last_heartbeat_at).total_seconds() if w.last_heartbeat_at else None
        lost = age is not None and age > OFFLINE_GRACE
        changed += _set(s, "heartbeat_lost", w.name, lost, f"{w.name}: агент перестал отправлять heartbeat", worker_id=w.id)
        free_gb = res.get("free_disk_gb")
        changed += _set(s, "low_disk", w.name, free_gb is not None and free_gb < (w.min_free_space_gb or 0),
                        f"{w.name}: свободного места {free_gb if free_gb is None else round(free_gb, 1)} ГБ < порога "
                        f"{w.min_free_space_gb} ГБ", worker_id=w.id)
        fc = forecastsvc.for_worker(s, w, now)
        eta = fc.eta_reserve_s if fc else None
        changed += _set(s, "disk_forecast", w.name, forecastsvc.should_alert(fc),
                        f"{w.name}: по прогнозу резерв свободного места будет исчерпан через "
                        f"{'—' if eta is None else str(int(eta // 60)) + ' мин'} "
                        f"(расход {abs(fc.slope_bps) / 1048576:.1f} МБ/с)" if fc else f"{w.name}: прогноз заполнения диска",
                        worker_id=w.id)
        cpu, ram = res.get("cpu_percent"), res.get("ram_pct")
        changed += _set(s, "high_cpu_ram", w.name, (cpu or 0) > 90 or (ram or 0) > 90,
                        f"{w.name}: высокая загрузка CPU/RAM (cpu={cpu}, ram={ram})", worker_id=w.id)
        wr, we, w429 = (met.get("window_requests") or 0), (met.get("window_errors") or 0), (met.get("window_429") or 0)
        changed += _set(s, "error_rate", w.name, wr >= 20 and we / wr > 0.3,
                        f"{w.name}: рост ошибок ({we}/{wr})", worker_id=w.id)
        changed += _set(s, "many_429", w.name, wr >= 10 and w429 / wr > 0.2,
                        f"{w.name}: много ответов 429 ({w429}/{wr})", worker_id=w.id)
        ver = (w.agent_version or "").split(".")[0]
        changed += _set(s, "agent_version_mismatch", w.name, bool(w.agent_version) and ver != major,
                        f"{w.name}: версия агента {w.agent_version} не соответствует координатору {COORDINATOR_VERSION}",
                        worker_id=w.id)
        changed += _set(s, "speed_drop", w.name, _speed_drop(s, w, now),
                        f"{w.name}: резкое снижение скорости обработки", worker_id=w.id)
    for job in s.scalars(select(m.Job).where(m.Job.state == JobState.running.value)):
        changed += _set(s, "job_stalled", str(job.id), _stalled(s, job, now),
                        f"задание {job.id} не продвигается", job_id=job.id)
        changed += _set(s, "parse_error_rate", str(job.id), _parse_errors(s, job, now),
                        f"задание {job.id}: растёт доля parse_error (возможно, изменилась вёрстка страницы)", job_id=job.id)
    return changed


def _speed_drop(s: Session, w: m.Worker, now: datetime) -> bool:
    rows = s.scalars(select(m.WorkerMetric).where(
        m.WorkerMetric.worker_id == w.id, m.WorkerMetric.ts >= now - timedelta(minutes=5),
        m.WorkerMetric.ids_per_s.is_not(None)).order_by(m.WorkerMetric.id)).all()
    if len(rows) < 8:
        return False
    vals = [r.ids_per_s for r in rows]
    avg = sum(vals[:-3]) / len(vals[:-3])
    recent = sum(vals[-3:]) / 3
    return avg > 1 and recent < 0.3 * avg


def _stalled(s: Session, job: m.Job, now: datetime) -> bool:
    open_chunks = s.scalar(select(func.count()).select_from(m.RangeChunk).where(
        m.RangeChunk.job_id == job.id, m.RangeChunk.status.in_(("queued", "leased")))) or 0
    has_more = job.range_end is None or job.next_start <= job.range_end
    if not open_chunks and not has_more:
        return False
    last = s.scalar(select(func.max(m.Item.updated_at)).where(m.Item.job_id == job.id))
    ref = last or job.started_at
    return ref is not None and (now - ref).total_seconds() > 180      # результаты приходят пачками: при низком лимите запросов это минуты


def _parse_errors(s: Session, job: m.Job, now: datetime) -> bool:
    since = now - timedelta(minutes=5)
    total = s.scalar(select(func.count()).select_from(m.Item).where(
        m.Item.job_id == job.id, m.Item.updated_at >= since, m.Item.status.in_(("failed", "found", "skipped", "completed",
                                                                                "download_queued")))) or 0
    bad = s.scalar(select(func.count()).select_from(m.Item).where(
        m.Item.job_id == job.id, m.Item.updated_at >= since, m.Item.reason_code == "parse_error")) or 0
    return total >= 10 and bad / total > 0.2
