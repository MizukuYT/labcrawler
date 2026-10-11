"""HTTP API заданий (раздел 16) с проверкой ролей."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.config import JobConfig, ServerCfg
from lc_coordinator.db import get_session
from lc_coordinator.security import CurrentUser, Role, require_role
from lc_coordinator.services import jobs as svc

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

viewer = require_role(Role.viewer)
operator = require_role(Role.operator)
admin = require_role(Role.administrator)


def ip_of(request: Request) -> str | None:
    return request.client.host if request.client else None


def _wrap(fn):
    try:
        return fn()
    except svc.JobError as e:
        raise HTTPException(e.status, str(e)) from None


class JobCreateReq(BaseModel):
    name: str = ""
    config_yaml: str | None = None
    config: dict[str, Any] | None = None


class LiveReq(BaseModel):
    threads: dict[str, int] | None = None
    threads_global: int | None = None
    global_rate_limit_rps: float | None = None
    download_rate_limit_rps: float | None = None
    max_connections: int | None = None
    worker_rate_limits: dict[str, float | None] | None = None
    download_threads: dict[str, int] | None = None
    bandwidth_limit_mbps: float | None = None
    bandwidth_auto: bool | None = None


class ServerEnabledReq(BaseModel):
    enabled: bool


def _parse_cfg(req: JobCreateReq) -> JobConfig:
    if (req.config_yaml is None) == (req.config is None):
        raise HTTPException(422, "укажите ровно одно из: config_yaml или config")
    try:
        return JobConfig.load_yaml(req.config_yaml) if req.config_yaml is not None else JobConfig.model_validate(req.config)
    except ValidationError as e:
        errs = [{"loc": ".".join(map(str, x["loc"])), "msg": x["msg"]} for x in e.errors()]
        raise HTTPException(422, errs) from None
    except Exception as e:  # yaml
        raise HTTPException(422, f"некорректная конфигурация: {e.__class__.__name__}") from None


@router.post("", status_code=201)
def create_job(req: JobCreateReq, request: Request, user: CurrentUser = Depends(operator), s: Session = Depends(get_session)):
    cfg = _parse_cfg(req)
    job, tokens = _wrap(lambda: svc.create_job(s, cfg, user, req.name, ip_of(request)))
    s.commit()
    out = svc.job_out(s, job)
    out["enrollment_tokens"] = tokens  # показываются один раз
    return out


@router.get("")
def list_jobs(user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    jobs = s.scalars(select(m.Job).order_by(m.Job.id.desc())).all()
    return [svc.job_out(s, j, with_stats=False) for j in jobs]


@router.get("/{job_id}")
def get_job(job_id: int, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    return _wrap(lambda: svc.job_out(s, svc.get_job(s, job_id)))


def _action(name: str):
    def handler(job_id: int, request: Request, user: CurrentUser = Depends(operator), s: Session = Depends(get_session)):
        job = _wrap(lambda: getattr(svc, name)(s, job_id, user, ip_of(request)))
        s.commit()
        return svc.job_out(s, job)

    handler.__name__ = f"job_{name}"
    return handler


for _n in ("start", "pause", "resume", "stop", "restart"):
    router.add_api_route(f"/{{job_id}}/{_n}", _action(_n), methods=["POST"])


@router.post("/{job_id}/retry-failed")
def retry_failed(job_id: int, request: Request, user: CurrentUser = Depends(operator), s: Session = Depends(get_session)):
    n = _wrap(lambda: svc.retry_failed(s, job_id, user, ip_of(request)))
    s.commit()
    return {"requeued": n}


@router.patch("/{job_id}/live")
def update_live(job_id: int, req: LiveReq, request: Request, user: CurrentUser = Depends(operator),
                s: Session = Depends(get_session)):
    job = _wrap(lambda: svc.update_live(s, job_id, user, ip_of(request), **req.model_dump(exclude_none=True)))
    s.commit()
    return svc.job_out(s, job)


@router.post("/{job_id}/servers", status_code=201)
def add_server(job_id: int, sc: ServerCfg, request: Request, user: CurrentUser = Depends(admin),
               s: Session = Depends(get_session)):
    w, tok = _wrap(lambda: svc.add_server(s, job_id, sc, user, ip_of(request)))
    s.commit()
    return {"worker_id": str(w.id), "name": w.name, "enrollment_token": tok}


@router.patch("/{job_id}/servers/{name}")
def server_enabled(job_id: int, name: str, req: ServerEnabledReq, request: Request,
                   user: CurrentUser = Depends(operator), s: Session = Depends(get_session)):
    link = _wrap(lambda: svc.set_server_enabled(s, job_id, name, req.enabled, user, ip_of(request)))
    s.commit()
    return {"name": name, "enabled": link.enabled}


@router.get("/{job_id}/items")
def items(job_id: int, status: str | None = None, worker: str | None = None, from_id: int | None = None,
          to_id: int | None = None, q: str | None = None, limit: int = Query(100, ge=1, le=10000),
          offset: int = Query(0, ge=0), format: str = Query("json", pattern="^(json|csv)$"),
          user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    svc.get_job  # noqa: B018
    _wrap(lambda: svc.get_job(s, job_id))
    rows, total = _wrap(lambda: svc.list_items(s, job_id, status=status, worker=worker, from_id=from_id,
                                               to_id=to_id, q=q, limit=limit, offset=offset))
    if format == "csv":
        return PlainTextResponse(svc.items_to_csv(rows), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="job{job_id}-items.csv"'})
    return {"total": total, "items": rows}


def _event_out(e: m.Event) -> dict:
    return {"id": e.id, "ts": e.ts, "level": e.level, "component": e.component, "job_id": e.job_id,
            "worker_id": str(e.worker_id) if e.worker_id else None, "chunk_id": e.chunk_id, "item_id": e.item_id,
            "op": e.op, "result": e.result, "error_code": e.error_code, "message": e.message}


@router.get("/{job_id}/events")
def events(job_id: int, level: str | None = None, worker_id: uuid.UUID | None = None, item_id: int | None = None,
           q: str | None = None, status: str | None = None, since: datetime | None = None,
           until: datetime | None = None, limit: int = Query(200, ge=1, le=2000), offset: int = Query(0, ge=0),
           user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    _wrap(lambda: svc.get_job(s, job_id))
    rows = svc.list_events(s, job_id, level=level, worker_id=worker_id, item_id=item_id, q=q, status=status,
                           since=since, until=until, limit=limit, offset=offset)
    return [_event_out(e) for e in rows]
