"""Желаемая конфигурация агента (потоки, лимиты), доставляемая в ответах heartbeat/lease.

Глобальный лимит rps делится между серверами пропорционально потокам; увеличение числа потоков
у сервера не отключает глобальный лимит (раздел 9).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m


def compute_desired(s: Session, job: m.Job, w: m.Worker) -> dict:
    jc = job.config.get("job", {})
    links = s.scalars(
        select(m.JobWorker).where(m.JobWorker.job_id == job.id, m.JobWorker.enabled.is_(True))
    ).all()
    link = next((l for l in links if l.worker_id == w.id), None)
    threads = (link.threads if link and link.threads else None) or w.threads or jc.get("threads") or 1
    total_threads = sum((l.threads or 1) for l in links) or threads
    glob = float(jc.get("global_rate_limit_rps", 2.0))
    share = glob * (threads / total_threads)
    if link and link.rate_limit_rps:
        share = min(share, link.rate_limit_rps)
    dl_glob = jc.get("download_rate_limit_rps") or glob
    return {
        "job_id": job.id,
        "threads": int(threads),
        "rate_share": round(share, 4),
        "download_rate_share": round(float(dl_glob) * (threads / total_threads), 4),
        "max_connections": jc.get("max_connections"),
        "request_timeout_seconds": jc.get("request_timeout_seconds", 20),
        "max_retries": jc.get("max_retries", 4),
        "retry_base_delay_seconds": jc.get("retry_base_delay_seconds", 1.0),
        "retry_max_delay_seconds": jc.get("retry_max_delay_seconds", 60.0),
        "url_template": jc.get("url_template", "http://kinescope.io/{id}"),
        "allowed_hosts": jc.get("allowed_hosts") or [],
        "download_policy": jc.get("download_policy") or "explicit_only",
        "hls_max_height": jc.get("hls_max_height"),
        "lease_seconds": job.lease_seconds,
        "job_state": job.state,
        "storage_path": w.storage_path,
        "min_free_space_gb": w.min_free_space_gb,
    }


def refresh_desired(s: Session, job: m.Job) -> None:
    """Пересчитать desired всем серверам задания; при изменении увеличить config_version."""
    links = s.scalars(select(m.JobWorker).where(m.JobWorker.job_id == job.id)).all()
    for l in links:
        w = s.get(m.Worker, l.worker_id)
        new = compute_desired(s, job, w) if l.enabled else {**(w.desired or {}), "disabled": True}
        # job_state меняется часто и доставляется отдельно, на версию конфига не влияет
        def key(d):
            return {k: v for k, v in (d or {}).items() if k != "job_state"}
        if key(new) != key(w.desired):
            w.config_version = (w.config_version or 0) + 1
        w.desired = new
    s.flush()
