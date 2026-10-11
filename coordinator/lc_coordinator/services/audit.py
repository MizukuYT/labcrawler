"""Журнал аудита действий пользователей и событий системы (разделы 5.1, 15)."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from lc_common.logging import get_logger, mask_secrets
from lc_coordinator import models as m

_log = get_logger(component="coordinator")


def audit(s: Session, *, user, action: str, target_type: str | None = None, target_id: Any = None,
          ip: str | None = None, details: dict | None = None, actor: str | None = None) -> m.AuditLog:
    """Запись аудита; секреты в details маскируются."""
    row = m.AuditLog(
        user_id=getattr(user, "id", None),
        actor=actor or getattr(user, "username", None) or "system",
        action=action,
        target_type=target_type,
        target_id=None if target_id is None else str(target_id),
        ip=ip,
        details=mask_secrets(details) if details else None,
    )
    s.add(row)
    return row


def emit_event(s: Session, *, level: str = "INFO", component: str = "coordinator", op: str | None = None,
               message: str = "", job_id: int | None = None, worker_id: uuid.UUID | None = None,
               chunk_id: int | None = None, item_id: int | None = None, result: str | None = None,
               error_code: str | None = None, data: dict | None = None) -> m.Event:
    """Событие для журнала (раздел 15) + дублирование в структурный лог."""
    row = m.Event(
        level=level, component=component, op=op, message=mask_secrets(message), job_id=job_id,
        worker_id=worker_id, chunk_id=chunk_id, item_id=item_id, result=result, error_code=error_code,
        data=mask_secrets(data) if data else None,
    )
    s.add(row)
    lg = _log.bind(job_id=job_id, worker_id=str(worker_id) if worker_id else None, chunk_id=chunk_id,
                   item_id=item_id)
    fn = {"ERROR": lg.error, "WARNING": lg.warning, "ALERT": lg.warning, "DEBUG": lg.debug}.get(level, lg.info)
    fn(message, op=op, result=result, error_code=error_code)
    return row
