"""Регистрация серверов/агентов, heartbeat, проверка доступности (раздел 5.1)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.schemas import HeartbeatReq, HeartbeatResp, RegisterReq, RegisterResp
from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.security import register_agent, worker_signing_key
from lc_coordinator.services import balancer
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.desired import refresh_desired
from lc_coordinator.services import metrics as metricsvc

COORDINATOR_VERSION = "1.0.0"
HEARTBEAT_INTERVAL = 5
OFFLINE_GRACE = 6 * HEARTBEAT_INTERVAL      # 30 с без heartbeat: канал между сетями (Tailscale, Wi-Fi) бывает рваным, а блок живёт по аренде 30 с


def db_now(s: Session) -> datetime:
    return s.scalar(select(func.clock_timestamp()))


def register(s: Session, req: RegisterReq, ip: str | None, settings=None) -> RegisterResp:
    w = s.scalars(select(m.Worker).where(m.Worker.name == req.name).with_for_update()).first()
    if w is None:
        # единый ответ для «нет такого сервера» и «неверный токен» — не раскрываем состав серверов
        raise HTTPException(401, "неверный или уже использованный токен регистрации")
    token = register_agent(s, w, req.enrollment_token)
    w.agent_version, w.last_addr = req.agent_version, ip
    w.status = "online" if w.status != "disabled" else "disabled"
    w.last_heartbeat_at = db_now(s)
    if req.resources:
        w.resources = req.resources
    audit(s, user=None, actor=f"agent:{w.name}", action="agent.register", target_type="worker", target_id=w.id,
          ip=ip, details={"agent_version": req.agent_version})
    emit_event(s, op="agent.register", worker_id=w.id, message=f"агент {w.name} зарегистрирован", result="ok")
    key = worker_signing_key(settings, w) if settings is not None else None
    return RegisterResp(worker_id=str(w.id), token=token, heartbeat_interval=HEARTBEAT_INTERVAL,
                        lease_seconds=30, signing_key=key.hex() if key else None)


def _resources_with_free_gb(res: dict) -> dict:
    out = dict(res)
    if out.get("disk_free") is not None:
        out["free_disk_gb"] = out["disk_free"] / 1024 ** 3
    if out.get("ram_total") and out.get("ram_used") is not None:
        out["ram_pct"] = 100.0 * out["ram_used"] / out["ram_total"]
    return out


def heartbeat(s: Session, w: m.Worker, req: HeartbeatReq, ip: str | None, settings=None) -> HeartbeatResp:
    now = db_now(s)
    was_offline = w.status == "offline"
    res = {**(w.resources or {}), **_resources_with_free_gb(req.resources)}  # пустой блок не затирает прежние данные
    res["active_checks"] = req.active_checks
    res["active_downloads"] = [d.model_dump() for d in req.active_downloads]
    res["metrics"] = req.metrics
    res["current_chunk_id"] = req.current_chunk_id
    res["update_state"] = req.update_state
    prev_denied = (w.resources or {}).get("lease_denied")
    if prev_denied:
        res["lease_denied"] = prev_denied
    w.resources = res
    w.last_heartbeat_at = now
    w.agent_version = req.agent_version
    if req.build_id:
        w.build_id = req.build_id[:32]
    if req.addr or ip:
        if w.last_addr and (req.addr or ip) != w.last_addr:
            emit_event(s, op="worker.addr_changed", worker_id=w.id,
                       message=f"адрес {w.name} изменился: {w.last_addr} -> {req.addr or ip}")
        w.last_addr = req.addr or ip
    if w.status != "disabled":
        w.status = "online"
    if was_offline:
        emit_event(s, op="worker.online", worker_id=w.id, message=f"{w.name} снова на связи", result="ok")
    metricsvc.store_sample(s, w, req.resources, req.metrics, req.active_checks, len(req.active_downloads))

    commands: list[str] = []
    if w.status == "disabled":
        commands.append("disabled")
    # «немедленная остановка»: отменить активные операции, если задание останавливается
    stopping = s.scalar(
        select(func.count()).select_from(m.RangeChunk).join(m.Job, m.Job.id == m.RangeChunk.job_id)
        .where(m.RangeChunk.leased_by == w.id, m.RangeChunk.status == "leased",
               m.Job.state.in_((JobState.stopping.value, JobState.stopped.value, JobState.completed.value,
                                JobState.failed.value)))) or 0
    if stopping:
        commands.append("cancel")
    # агент держит блок, который ему уже не принадлежит (аренда истекла и выдана другому)
    if req.current_chunk_id is not None:
        ch = s.get(m.RangeChunk, req.current_chunk_id)
        if ch is None or ch.leased_by != w.id or ch.status != "leased":
            commands.append(f"drop_chunk:{req.current_chunk_id}")
    desired = dict(w.desired or {})
    job_id = desired.get("job_id")
    if job_id:
        job = s.get(m.Job, job_id)
        if job:
            desired["job_state"] = job.state
    if settings is not None:       # автообновление: пакет предлагается только выбранному на раскатку серверу
        from lc_coordinator.services import rollout

        upd = rollout.update_for(s, w, worker_signing_key(settings, w))
        if upd:
            desired["update"] = upd
    return HeartbeatResp(config_version=w.config_version or 0, desired=desired, commands=commands,
                         heartbeat_interval=HEARTBEAT_INTERVAL)


def snapshot(s: Session, w: m.Worker) -> balancer.WorkerSnapshot:
    res = w.resources or {}
    met = res.get("metrics", {}) or {}
    active_chunks = s.scalar(select(func.count()).select_from(m.RangeChunk).where(
        m.RangeChunk.leased_by == w.id, m.RangeChunk.status == "leased")) or 0
    threads = (w.desired or {}).get("threads") or w.threads
    return balancer.WorkerSnapshot(
        active_chunks=active_chunks,
        free_threads=None if threads is None else max(0, threads - (res.get("active_checks") or 0)),
        avg_rate=met.get("ids_per_s") or 0.0,
        cpu=res.get("cpu_percent"), ram_pct=res.get("ram_pct"), free_disk_gb=res.get("free_disk_gb"),
        min_free_gb=w.min_free_space_gb or 0.0,
        active_downloads=len(res.get("active_downloads") or []),
        queued_downloads=int(met.get("download_queue_size") or 0),
        window_requests=met.get("window_requests") or 0, window_errors=met.get("window_errors") or 0,
        disk_io_bps=(res.get("disk_read_bps") or 0) + (res.get("disk_write_bps") or 0) if res.get("disk_read_bps") is not None else None,
        net_bps=(res.get("net_in_bps") or 0) + (res.get("net_out_bps") or 0) if res.get("net_in_bps") is not None else None,
    )


def current_chunks(s: Session, worker_id) -> list[dict]:
    rows = s.execute(select(m.RangeChunk).where(m.RangeChunk.leased_by == worker_id, m.RangeChunk.status == "leased")).scalars()
    return [{"id": c.id, "job_id": c.job_id, "range_start": c.range_start, "range_end": c.range_end,
             "next_id": c.next_id, "attempt": c.attempt} for c in rows]


def worker_out(w: m.Worker, now: datetime | None = None, chunks: list[dict] | None = None) -> dict:
    """Публичное представление: без хэшей токенов и без секретов."""
    res = w.resources or {}
    hb_age = None
    if w.last_heartbeat_at and now:
        hb_age = (now - w.last_heartbeat_at).total_seconds()
    return {
        "id": str(w.id), "name": w.name, "host": w.host, "ssh_port": w.ssh_port, "ssh_user": w.ssh_user,
        "storage_path": w.storage_path, "min_free_space_gb": w.min_free_space_gb, "threads": w.threads,
        "rate_limit_rps": w.rate_limit_rps, "status": w.status, "agent_version": w.agent_version,
        "last_addr": w.last_addr, "last_heartbeat_at": w.last_heartbeat_at, "heartbeat_age_s": hb_age,
        "config_version": w.config_version, "desired": w.desired,
        "resources": {k: v for k, v in res.items() if k not in ("lease_denied",)},
        "lease_denied": res.get("lease_denied"),
        "current_chunks": chunks or [],
        "build_id": w.build_id,
    }


def mark_offline(s: Session, now: datetime | None = None, grace: float = OFFLINE_GRACE) -> int:
    """Серверы без heartbeat дольше OFFLINE_GRACE помечаются offline."""
    now = now or db_now(s)
    n = 0
    for w in s.scalars(select(m.Worker).where(m.Worker.status == "online")):
        if w.last_heartbeat_at is None or (now - w.last_heartbeat_at).total_seconds() > grace:
            w.status = "offline"
            emit_event(s, level="WARNING", op="worker.offline", worker_id=w.id, result="offline",
                       message=f"{w.name}: нет heartbeat более {grace:.0f} с")
            n += 1
    return n


def patch_worker(s: Session, w: m.Worker, *, user, ip, status: str | None = None, threads: int | None = None,
                 rate_limit_rps: float | None = None, host: str | None = None,
                 min_free_space_gb: float | None = None) -> m.Worker:
    changes: dict = {}
    if status is not None:
        if status not in ("enabled", "disabled"):
            raise HTTPException(422, "status должен быть enabled или disabled")
        w.status = "disabled" if status == "disabled" else ("offline" if w.status == "disabled" else w.status)
        changes["status"] = status
    if threads is not None:
        if threads < 1:
            raise HTTPException(422, "threads должно быть >= 1")
        w.threads = threads
        for l in s.scalars(select(m.JobWorker).where(m.JobWorker.worker_id == w.id)):
            l.threads = threads
        changes["threads"] = threads
    if rate_limit_rps is not None:
        w.rate_limit_rps = rate_limit_rps or None
        for l in s.scalars(select(m.JobWorker).where(m.JobWorker.worker_id == w.id)):
            l.rate_limit_rps = rate_limit_rps or None
        changes["rate_limit_rps"] = rate_limit_rps
    if host is not None:
        w.host = host
        changes["host"] = host
    if min_free_space_gb is not None:
        if min_free_space_gb < 0:
            raise HTTPException(422, "min_free_space_gb должно быть >= 0")
        w.min_free_space_gb = min_free_space_gb
        changes["min_free_space_gb"] = min_free_space_gb
    s.flush()
    for jid in {l.job_id for l in s.scalars(select(m.JobWorker).where(m.JobWorker.worker_id == w.id))}:
        job = s.get(m.Job, jid)
        job.desired_version += 1
        refresh_desired(s, job)
    audit(s, user=user, action="worker.patch", target_type="worker", target_id=w.id, ip=ip, details=changes)
    emit_event(s, op="worker.patch", worker_id=w.id, message=f"изменён сервер {w.name}", data=changes)
    return w
