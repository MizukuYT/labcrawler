"""API расширений раздела 24: трассировка, кластер координаторов, обновление агентов, квоты, уведомления, сводка."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.db import get_session
from lc_coordinator.security import CurrentUser, Role, current_worker, require_role, user_role
from lc_coordinator.services import ha, insights, notify, quotas, rollout
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import tracing as tracesvc
from lc_coordinator.services.audit import audit

router = APIRouter(tags=["ops"])
viewer = require_role(Role.viewer)
admin = require_role(Role.administrator)


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# ---------------------------------------------------------------- трассировка

@router.get("/api/traces")
def list_traces(job_id: int | None = None, worker_id: uuid.UUID | None = None, chunk_id: int | None = None,
                limit: int = Query(50, ge=1, le=500), user: CurrentUser = Depends(viewer),
                s: Session = Depends(get_session)):
    return tracesvc.list_traces(s, job_id=job_id, worker_id=worker_id, chunk_id=chunk_id, limit=limit)


@router.get("/api/traces/{trace_id}")
def get_trace(trace_id: str, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    tr = tracesvc.get_trace(s, trace_id.lower())
    if tr is None:
        raise HTTPException(404, "трейс не найден (возможно, спаны ещё не сохранены)")
    return tr


# ---------------------------------------------------------------- кластер координаторов

@router.get("/api/cluster")
def cluster(request: Request, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    cl = getattr(request.app.state, "cluster", None)
    return {"self": getattr(request.app.state, "node_id", None), "is_leader": bool(cl and cl.is_leader),
            "nodes": ha.list_nodes(s)}


# ---------------------------------------------------------------- пакет агента и автообновление

@router.get("/api/agent/package")
def agent_package(w: m.Worker = Depends(current_worker)):
    """Пакет агента (tar.gz) для самообновления; проверка — SHA-256 и подпись из ответа heartbeat."""
    data, build, sha = rollout.package()
    return Response(content=data, media_type="application/gzip",
                    headers={"X-LC-Build": build, "X-LC-Sha256": sha, "Cache-Control": "no-store"})


class RolloutReq(BaseModel):
    enabled: bool
    reset_failures: bool = False


@router.get("/api/agent/rollout")
def rollout_status(user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    return rollout.status(s)


@router.post("/api/agent/rollout")
def rollout_set(req: RolloutReq, request: Request, user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    rollout.set_enabled(s, req.enabled, user, _ip(request), req.reset_failures)
    s.commit()
    return rollout.status(s)


# ---------------------------------------------------------------- квоты

class QuotaReq(BaseModel):
    max_active_jobs: int | None = None
    max_running_jobs: int | None = None
    max_ids_per_job: int | None = None
    max_servers_per_job: int | None = None
    max_total_bytes: int | None = None


@router.get("/api/users")
def list_users(user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    out = []
    for u in s.scalars(select(m.User).order_by(m.User.username)):
        role = user_role(s, u.id)
        out.append({"id": u.id, "username": u.username, "role": role.name if role else None, "active": u.is_active,
                    "quota": quotas.effective_quota(s, u.id), "usage": quotas.usage(s, u.id)})
    return out


@router.get("/api/me/quota")
def my_quota(user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    return {"quota": quotas.effective_quota(s, user.id), "usage": quotas.usage(s, user.id)}


@router.get("/api/quotas/default")
def get_default_quota(user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    return quotas.default_quota(s)


@router.put("/api/quotas/default")
def put_default_quota(req: QuotaReq, request: Request, user: CurrentUser = Depends(admin),
                      s: Session = Depends(get_session)):
    vals = req.model_dump()
    if any(v is not None and v < 0 for v in vals.values()):
        raise HTTPException(422, "значения квот должны быть >= 0")
    res = quotas.set_default_quota(s, vals)
    audit(s, user=user, action="quota.default", ip=_ip(request), details=res)
    s.commit()
    return res


@router.put("/api/users/{user_id}/quota")
def put_user_quota(user_id: int, req: QuotaReq, request: Request, user: CurrentUser = Depends(admin),
                   s: Session = Depends(get_session)):
    if s.get(m.User, user_id) is None:
        raise HTTPException(404, "пользователь не найден")
    try:
        quotas.set_user_quota(s, user_id, req.model_dump())
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    audit(s, user=user, action="quota.set", target_type="user", target_id=user_id, ip=_ip(request),
          details=req.model_dump())
    s.commit()
    return {"quota": quotas.effective_quota(s, user_id), "usage": quotas.usage(s, user_id)}


# ---------------------------------------------------------------- уведомления

class ChannelReq(BaseModel):
    name: str
    kind: str
    config: dict[str, Any]
    min_level: str = "WARNING"
    ops: list[str] | None = None
    enabled: bool = True


class ChannelPatch(BaseModel):
    config: dict[str, Any] | None = None
    min_level: str | None = None
    ops: list[str] | None = None
    enabled: bool | None = None


def _channel(s: Session, cid: int) -> m.NotificationChannel:
    ch = s.get(m.NotificationChannel, cid)
    if ch is None:
        raise HTTPException(404, "канал не найден")
    return ch


def _check_level(level: str) -> str:
    if level.upper() not in notify.LEVELS:
        raise HTTPException(422, f"уровень должен быть одним из {', '.join(notify.LEVELS)}")
    return level.upper()


@router.get("/api/notifications/channels")
def list_channels(user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    return [notify.public_channel(c) for c in s.scalars(select(m.NotificationChannel).order_by(m.NotificationChannel.name))]


@router.post("/api/notifications/channels", status_code=201)
def create_channel(req: ChannelReq, request: Request, user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    try:
        cfg = notify.validate_config(req.kind, req.config)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    ch = m.NotificationChannel(name=req.name[:64], kind=req.kind, config=cfg, min_level=_check_level(req.min_level),
                               ops=req.ops, enabled=req.enabled)
    s.add(ch)
    try:
        s.flush()
    except IntegrityError:
        s.rollback()
        raise HTTPException(409, "канал с таким именем уже существует") from None
    audit(s, user=user, action="notify.channel.create", target_type="channel", target_id=ch.id, ip=_ip(request),
          details={"name": ch.name, "kind": ch.kind})
    s.commit()
    return notify.public_channel(ch)


@router.patch("/api/notifications/channels/{cid}")
def patch_channel(cid: int, req: ChannelPatch, request: Request, user: CurrentUser = Depends(admin),
                  s: Session = Depends(get_session)):
    ch = _channel(s, cid)
    if req.config is not None:
        try:
            ch.config = notify.validate_config(ch.kind, req.config)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
    if req.min_level is not None:
        ch.min_level = _check_level(req.min_level)
    if req.ops is not None:
        ch.ops = req.ops or None
    if req.enabled is not None:
        ch.enabled = req.enabled
    audit(s, user=user, action="notify.channel.update", target_type="channel", target_id=ch.id, ip=_ip(request))
    s.commit()
    return notify.public_channel(ch)


@router.delete("/api/notifications/channels/{cid}")
def delete_channel(cid: int, request: Request, user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    ch = _channel(s, cid)
    audit(s, user=user, action="notify.channel.delete", target_type="channel", target_id=ch.id, ip=_ip(request),
          details={"name": ch.name})
    s.delete(ch)
    s.commit()
    return {"deleted": cid}


@router.post("/api/notifications/channels/{cid}/test")
def test_channel(cid: int, request: Request, user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    """Немедленная проверка канала: тестовое сообщение отправляется синхронно, результат возвращается."""
    ch = _channel(s, cid)
    try:
        notify.send(ch, "LabCrawler [TEST] проверка канала", "Если вы видите это сообщение, канал настроен верно.",
                    "INFO", request.app.state.secrets)
        ok, err = True, None
    except (notify.DeliveryError, ValueError) as e:
        ok, err = False, str(e)[:200]
    audit(s, user=user, action="notify.channel.test", target_type="channel", target_id=ch.id, ip=_ip(request),
          details={"ok": ok})
    s.commit()
    return {"ok": ok, "error": err}


@router.get("/api/notifications")
def list_notifications(limit: int = Query(50, ge=1, le=500), user: CurrentUser = Depends(admin),
                       s: Session = Depends(get_session)):
    return notify.recent(s, limit)


# ---------------------------------------------------------------- сводка по заданию

@router.get("/api/jobs/{job_id}/insights")
def job_insights(job_id: int, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    try:
        job = jobsvc.get_job(s, job_id)
    except jobsvc.JobError as e:
        raise HTTPException(e.status, str(e)) from None
    return insights.job_insights(s, job)

