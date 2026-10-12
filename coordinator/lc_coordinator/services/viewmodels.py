"""Данные для веб-интерфейса: панель, серверы (разделы 11.1, 11.2)."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.progress import progress_ratio
from lc_coordinator import models as m
from lc_coordinator.services import alerts as alertsvc
from lc_coordinator.services import forecast as forecastsvc
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import metrics as metricsvc
from lc_coordinator.services.workers import db_now


def worker_vm(s: Session, w: m.Worker, now: datetime) -> dict:
    res = w.resources or {}
    met = res.get("metrics", {}) or {}
    chunks = s.execute(select(m.RangeChunk.id, m.RangeChunk.job_id, m.RangeChunk.range_start, m.RangeChunk.range_end,
                              m.RangeChunk.next_id, m.RangeChunk.lease_expires_at).where(
        m.RangeChunk.leased_by == w.id, m.RangeChunk.status == "leased")).all()
    downloads = res.get("active_downloads") or []
    age = (now - w.last_heartbeat_at).total_seconds() if w.last_heartbeat_at else None
    ram_t, ram_u = res.get("ram_total"), res.get("ram_used")
    fc = forecastsvc.for_worker(s, w, now)
    return {
        "id": str(w.id), "name": w.name, "host": w.host, "addr": w.last_addr, "hostname": res.get("hostname"), "status": w.status,
        "agent_version": w.agent_version, "heartbeat_age": age,
        "chunks": [{"id": c.id, "job_id": c.job_id, "start": c.range_start, "end": c.range_end, "next_id": c.next_id}
                   for c in chunks],
        "threads": (w.desired or {}).get("threads") or w.threads,
        "active_checks": res.get("active_checks") or 0,
        "active_downloads": len(downloads),
        "downloads": [{"item_id": d.get("item_id"), "title": d.get("title"), "done": d.get("bytes_done") or 0,
                       "total": d.get("bytes_total"), "speed": d.get("speed_bps") or 0.0,
                       "ratio": progress_ratio(d.get("bytes_done") or 0, d.get("bytes_total")) if d.get("bytes_total") else None}
                      for d in downloads],
        "cpu": res.get("cpu_percent"), "load1": res.get("load1"),
        "ram_total": ram_t, "ram_used": ram_u, "ram_pct": res.get("ram_pct"),
        "swap_used": res.get("swap_used"),
        "disk_total": res.get("disk_total"), "disk_free": res.get("disk_free"),
        "net_in": res.get("net_in_bps"), "net_out": res.get("net_out_bps"),
        "disk_read": res.get("disk_read_bps"), "disk_write": res.get("disk_write_bps"),
        "open_files": res.get("open_files"), "connections": res.get("connections"),
        "errors": met.get("final_errors") or 0, "retries": met.get("retries") or 0,
        "uptime": res.get("agent_uptime_s"), "ids_per_s": met.get("ids_per_s") or 0.0,
        "download_bps": met.get("download_bps") or sum((x.get("speed_bps") or 0) for x in downloads),
        "lease_denied": res.get("lease_denied"), "min_free_gb": w.min_free_space_gb,
        "http_status": met.get("http_status") or {},
        "download_queue": met.get("download_queue_size"), "download_threads": met.get("download_threads"),
        "check_queue": met.get("check_queue_size"), "build_id": w.build_id, "forecast": fc.to_dict() if fc else None,
    }


def workers_vm(s: Session, job_id: int | None = None) -> list[dict]:
    now = db_now(s)
    q = select(m.Worker).order_by(m.Worker.name)
    if job_id is not None:
        q = q.join(m.JobWorker, m.JobWorker.worker_id == m.Worker.id).where(m.JobWorker.job_id == job_id)
    return [worker_vm(s, w, now) for w in s.scalars(q)]


def dashboard_vm(s: Session, job: m.Job) -> dict:
    now = db_now(s)
    out = jobsvc.job_out(s, job)
    st = out["stats"]
    sp = metricsvc.job_speed(s, job, st["processed"], st["bytes_downloaded"], now)
    ws = workers_vm(s, job.id)
    links = {l.worker_id: l for l in s.scalars(select(m.JobWorker).where(m.JobWorker.job_id == job.id))}
    online = [w for w in ws if w["status"] == "online"]
    sp["active_threads"] = sum(w["active_checks"] + w["active_downloads"] for w in online)
    total = st["total_ids"]
    open_alerts = alertsvc.open_alerts(s)
    return {
        "job": out, "stats": st, "speed": sp,
        "ratio": progress_ratio(st["processed"], total),
        "eta_indeterminate": job.range_end is None,
        "active_servers": len(online), "servers_total": len(ws), "workers": ws,
        "alerts": [{"level": e.level, "code": e.error_code, "message": e.message, "ts": e.ts} for e in open_alerts[:10]],
        "enabled_links": sum(1 for l in links.values() if l.enabled),
    }


def sparkline(values: list[float | None], width: int = 220, height: int = 36) -> dict:
    """Точки polyline для SVG (в UI без inline-стилей/скриптов)."""
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return {"points": "", "max": max(vals, default=0)}
    hi = max(vals) or 1.0
    step = width / (len(values) - 1)
    pts = []
    for i, v in enumerate(values):
        if v is None:
            continue
        pts.append(f"{i * step:.1f},{height - (v / hi) * (height - 4) - 2:.1f}")
    return {"points": " ".join(pts), "max": hi}


def worker_history(s: Session, worker_id, minutes: int = 15) -> dict:
    since = db_now(s) - timedelta(minutes=minutes)
    rows = s.scalars(select(m.WorkerMetric).where(m.WorkerMetric.worker_id == worker_id, m.WorkerMetric.ts >= since)
                     .order_by(m.WorkerMetric.id).limit(400)).all()
    return {
        "cpu": sparkline([r.cpu_percent for r in rows]),
        "ids": sparkline([r.ids_per_s for r in rows]),
        "dl": sparkline([r.download_bps for r in rows]),
        "net": sparkline([(r.net_in_bps or 0) + (r.net_out_bps or 0) if r.net_in_bps is not None else None for r in rows]),
        "samples": len(rows),
    }
