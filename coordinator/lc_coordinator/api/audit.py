"""Журнал аудита через API (только администратор)."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.db import get_session
from lc_coordinator.security import CurrentUser, Role, require_role

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(actor: str | None = None, action: str | None = None, since: datetime | None = None,
               until: datetime | None = None, limit: int = Query(200, ge=1, le=2000), offset: int = Query(0, ge=0),
               user: CurrentUser = Depends(require_role(Role.administrator)), s: Session = Depends(get_session)):
    q = select(m.AuditLog)
    if actor:
        q = q.where(m.AuditLog.actor == actor)
    if action:
        like = "%" + action.replace("%", "\\%").replace("_", "\\_") + "%"
        q = q.where(m.AuditLog.action.ilike(like, escape="\\"))
    if since:
        q = q.where(m.AuditLog.ts >= since)
    if until:
        q = q.where(m.AuditLog.ts <= until)
    rows = s.scalars(q.order_by(m.AuditLog.id.desc()).limit(limit).offset(offset)).all()
    return [{"id": a.id, "ts": a.ts, "actor": a.actor, "action": a.action, "target_type": a.target_type,
             "target_id": a.target_id, "ip": a.ip, "details": a.details} for a in rows]
