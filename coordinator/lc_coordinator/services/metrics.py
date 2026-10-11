"""Сохранение и агрегация метрик (раздел 12)."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from lc_common.progress import eta_seconds
from lc_coordinator import models as m

TECH_KEYS = ("cpu_percent", "load1", "ram_total", "ram_used", "swap_used", "disk_total", "disk_free",
             "disk_read_bps", "disk_write_bps", "net_in_bps", "net_out_bps", "open_files", "connections",
             "agent_uptime_s")
APP_KEYS = ("ids_per_s", "http_requests", "http_status", "found", "active_checks", "active_downloads",
            "download_bps", "avg_check_ms", "avg_download_s", "queue_size", "retries", "final_errors",
            "oldest_queue_age_s")
EXTRA_KEYS = ("window_requests", "window_errors", "window_429", "threads_total", "bytes_downloaded")


def store_sample(s: Session, w: m.Worker, resources: dict, metrics: dict, active_checks: int = 0,
                 active_downloads: int = 0) -> m.WorkerMetric:
    merged = {**resources, **metrics}
    merged.setdefault("active_checks", active_checks)
    merged.setdefault("active_downloads", active_downloads)
    row = m.WorkerMetric(worker_id=w.id)
    for k in TECH_KEYS + APP_KEYS:
        if k in merged and merged[k] is not None:
            setattr(row, k, merged[k])
    row.extra = {k: merged[k] for k in EXTRA_KEYS if k in merged} or None
    s.add(row)
    return row


def prune(s: Session, keep: timedelta = timedelta(hours=24), now: datetime | None = None) -> int:
    cutoff = (now or s.scalar(select(func.now()))) - keep
    return s.execute(delete(m.WorkerMetric).where(m.WorkerMetric.ts < cutoff)).rowcount


def latest_per_worker(s: Session, since: timedelta = timedelta(seconds=30)) -> list[m.WorkerMetric]:
    cutoff = s.scalar(select(func.now())) - since
    sub = (select(m.WorkerMetric.worker_id, func.max(m.WorkerMetric.id).label("mid"))
           .where(m.WorkerMetric.ts >= cutoff).group_by(m.WorkerMetric.worker_id).subquery())
    return list(s.scalars(select(m.WorkerMetric).join(sub, m.WorkerMetric.id == sub.c.mid)))


def job_speed(s: Session, job: m.Job, processed: int, bytes_downloaded: int, now: datetime | None = None) -> dict:
    """Текущая и средняя скорость обработки/загрузки, ETA (None для бесконечного диапазона)."""
    now = now or s.scalar(select(func.now()))
    rows = latest_per_worker(s)
    cur_ids = sum(r.ids_per_s or 0 for r in rows)
    cur_bps = sum(r.download_bps or 0 for r in rows)
    elapsed = (now - job.started_at).total_seconds() if job.started_at else 0
    avg_ids = processed / elapsed if elapsed > 0 else 0.0
    avg_bps = bytes_downloaded / elapsed if elapsed > 0 else 0.0
    total = None if job.range_end is None else job.range_end - job.range_start + 1
    remaining = None if total is None else max(0, total - processed)
    rate = cur_ids or avg_ids
    return {"ids_per_s": cur_ids, "avg_ids_per_s": avg_ids, "download_bps": cur_bps, "avg_download_bps": avg_bps,
            "eta_seconds": eta_seconds(remaining, rate), "active_threads": sum(
                (r.active_checks or 0) for r in rows)}
