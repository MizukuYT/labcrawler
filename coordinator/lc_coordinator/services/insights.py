"""Сводка по возможностям раздела 24 для одного задания: дедупликация, репликация, пропускная способность,
автомасштабирование, адаптивные блоки, очереди проверки/загрузки."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.services import adaptive, autoscale, bandwidth
from lc_coordinator.services.workers import db_now


def _file_base(job_id: int):
    return (select(m.FileRec).join(m.Download, m.Download.id == m.FileRec.download_id)
            .join(m.Item, m.Item.id == m.Download.item_id).where(m.Item.job_id == job_id))


def dedup_stats(s: Session, job_id: int) -> dict:
    base = _file_base(job_id).subquery()
    total, total_b = s.execute(select(func.count(), func.coalesce(func.sum(base.c.size), 0))).one()
    dups, dup_b = s.execute(select(func.count(), func.coalesce(func.sum(base.c.size), 0)).where(
        base.c.dedup_of.is_not(None))).one()
    return {"files": total, "bytes": int(total_b), "duplicates": dups, "saved_bytes": int(dup_b)}


def replication_stats(s: Session, job_id: int) -> dict:
    base = _file_base(job_id).subquery()
    total = s.scalar(select(func.count()).select_from(base)) or 0
    done, done_b = s.execute(select(func.count(), func.coalesce(func.sum(base.c.size), 0)).where(
        base.c.replicated_at.is_not(None))).one()
    err = s.scalar(select(func.count()).select_from(base).where(base.c.replica_error.is_not(None),
                                                                 base.c.replicated_at.is_(None))) or 0
    return {"files": total, "replicated": done, "replicated_bytes": int(done_b), "errors": err, "pending": total - done - err}


def worker_queues(w: m.Worker) -> dict:
    met = ((w.resources or {}).get("metrics") or {})
    return {"check_queue": met.get("check_queue_size"), "check_threads": met.get("threads_total"),
            "download_queue": met.get("download_queue_size"), "download_threads": met.get("download_threads"),
            "download_queue_oldest_s": met.get("download_queue_oldest_s"),
            "replication_queue": met.get("replication_queue_size")}


def job_insights(s: Session, job: m.Job) -> dict:
    jc = job.config.get("job", {}) or {}
    rows = s.execute(select(m.JobWorker, m.Worker).join(m.Worker, m.Worker.id == m.JobWorker.worker_id)
                     .where(m.JobWorker.job_id == job.id).order_by(m.Worker.name)).all()
    workers = []
    for l, w in rows:
        workers.append({"name": w.name, "enabled": l.enabled, "standby": l.standby, "status": w.status,
                        "rate_ids_s": round(adaptive.worker_rate(s, job, w) or 0.0, 2),
                        "next_chunk_size": adaptive.chunk_size_for(s, job, w),
                        "bandwidth_mbps": round((l.bandwidth_bps or 0) / bandwidth.MBIT, 2) if l.bandwidth_bps else None,
                        **worker_queues(w)})
    rest = autoscale.remaining_ids(s, job)
    rate = sum(((w.resources or {}).get("metrics") or {}).get("ids_per_s") or 0.0 for l, w in rows
               if l.enabled and w.status == "online")
    return {
        "adaptive_chunks": jc.get("adaptive_chunks"), "dedup": {**(jc.get("dedup") or {}), **dedup_stats(s, job.id)},
        "replication": {"config": {k: v for k, v in (jc.get("replication") or {}).items()
                                   if k not in ("access_key_ref", "secret_key_ref")}, **replication_stats(s, job.id)},
        "bandwidth": bandwidth.snapshot(s, job),
        "autoscale": {"config": jc.get("autoscale"), "remaining_ids": rest,
                      "eta_s": (rest / rate) if (rest and rate > 0) else None,
                      "active": sum(1 for l, w in rows if l.enabled and w.status == "online"),
                      "standby": sum(1 for l, w in rows if l.standby and not l.enabled)},
        "limits": jc.get("limits"), "workers": workers, "generated_at": db_now(s),
    }
