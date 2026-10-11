"""API воркеров и агентов (раздел 16)."""
from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common.schemas import (
    CompleteReq, FailReq, HeartbeatReq, HeartbeatResp, LeasedChunk, ProgressReq, RegisterReq, RegisterResp,
)
from lc_coordinator import models as m
from lc_coordinator.db import get_session
from lc_coordinator.security import CurrentUser, Role, check_agent_api, require_role, require_worker
from lc_coordinator.services import balancer, ingest, leasing
from lc_coordinator.services import workers as wsvc
from lc_coordinator.services.audit import emit_event

router = APIRouter(prefix="/api/workers", tags=["workers"])
viewer = require_role(Role.viewer)
operator = require_role(Role.operator)


def ip_of(request: Request) -> str | None:
    return request.client.host if request.client else None


# ------------------------------------------------------------- агентские методы

@router.post("/register", response_model=RegisterResp)
def register(req: RegisterReq, request: Request, s: Session = Depends(get_session)):
    check_agent_api(request.headers.get("X-Agent-Api"))
    return wsvc.register(s, req, ip_of(request))


@router.post("/{worker_id}/heartbeat", response_model=HeartbeatResp)
def heartbeat(worker_id: uuid.UUID, req: HeartbeatReq, request: Request, w: m.Worker = Depends(require_worker),
              s: Session = Depends(get_session)):
    return wsvc.heartbeat(s, w, req, ip_of(request))


@router.post("/{worker_id}/lease", response_model=LeasedChunk, responses={204: {"description": "нет работы"}})
def lease(worker_id: uuid.UUID, w: m.Worker = Depends(require_worker), s: Session = Depends(get_session)):
    def gate(worker: m.Worker) -> None:
        d = balancer.can_lease(wsvc.snapshot(s, worker))
        res = dict(worker.resources or {})
        if not d.allowed:
            if res.get("lease_denied") != d.reason:   # событие только при смене причины, без спама
                emit_event(s, level="WARNING", op="lease.denied", worker_id=worker.id, error_code=d.reason,
                           result="denied", message=f"{worker.name}: выдача блоков приостановлена ({d.reason})")
            res["lease_denied"] = d.reason
            worker.resources = res
            s.commit()
            raise leasing.LeaseDenied(d.reason)
        if res.get("lease_denied"):
            res.pop("lease_denied")
            worker.resources = res
            emit_event(s, op="lease.allowed", worker_id=worker.id, result="ok",
                       message=f"{worker.name}: выдача блоков возобновлена")

    try:
        chunk = leasing.lease(s, w.id, gate=gate)
    except leasing.LeaseDenied as e:
        return Response(status_code=204, headers={"X-Lease-Denied": e.reason})
    if chunk is None:
        return Response(status_code=204)
    return chunk


@router.post("/{worker_id}/progress")
def progress(worker_id: uuid.UUID, req: ProgressReq, w: m.Worker = Depends(require_worker),
             s: Session = Depends(get_session)):
    try:
        return ingest.save_progress(s, w, req)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None


@router.post("/{worker_id}/complete")
def complete(worker_id: uuid.UUID, req: CompleteReq, w: m.Worker = Depends(require_worker),
             s: Session = Depends(get_session)):
    try:
        ch = leasing.complete(s, req.chunk_id, w.id, req.attempt)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None
    return {"chunk_id": ch.id, "status": ch.status}


@router.post("/{worker_id}/fail")
def fail(worker_id: uuid.UUID, req: FailReq, w: m.Worker = Depends(require_worker),
         s: Session = Depends(get_session)):
    try:
        ch = leasing.fail(s, req.chunk_id, w.id, req.attempt, req.error_code, req.next_id, req.message)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None
    return {"chunk_id": ch.id, "status": ch.status}


# ------------------------------------------------------------- пользовательские методы

class WorkerPatch(BaseModel):
    status: str | None = None          # enabled | disabled
    threads: int | None = None
    rate_limit_rps: float | None = None
    host: str | None = None


@router.get("")
def list_workers(user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    now = wsvc.db_now(s)
    return [wsvc.worker_out(w, now) for w in s.scalars(select(m.Worker).order_by(m.Worker.name))]


@router.get("/{worker_id}")
def get_worker(worker_id: uuid.UUID, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    return wsvc.worker_out(w, wsvc.db_now(s))


@router.patch("/{worker_id}")
def patch_worker(worker_id: uuid.UUID, req: WorkerPatch, request: Request, user: CurrentUser = Depends(operator),
                 s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    wsvc.patch_worker(s, w, user=user, ip=ip_of(request), **req.model_dump(exclude_none=True))
    s.commit()
    return wsvc.worker_out(w, wsvc.db_now(s))


@router.get("/{worker_id}/metrics")
def worker_metrics(worker_id: uuid.UUID, since: datetime | None = None, limit: int = Query(200, ge=1, le=5000),
                   user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    q = select(m.WorkerMetric).where(m.WorkerMetric.worker_id == worker_id)
    if since:
        q = q.where(m.WorkerMetric.ts >= since)
    rows = s.scalars(q.order_by(m.WorkerMetric.id.desc()).limit(limit)).all()
    cols = [c.name for c in m.WorkerMetric.__table__.columns if c.name not in ("worker_id",)]
    return [{c: getattr(r, c) for c in cols} for r in reversed(rows)]
