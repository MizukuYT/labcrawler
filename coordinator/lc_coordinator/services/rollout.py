"""Автоматическое обновление агентов (раздел 24): поэтапная раскатка пакета агента с координатора.

Целевая сборка — код `lc_agent`/`lc_common`, поставляемый вместе с координатором (обновили образ координатора — агенты
подтянутся сами). Раскатка включается администратором и идёт строго по одному серверу:
1. выбирается один устаревший сервер (предпочтительно без активных блоков);
2. ему в ответе heartbeat выдаётся `update` {build, sha256, size, url, signature}: агент прекращает брать блоки,
   возвращает текущие с контрольными точками, скачивает пакет, проверяет SHA-256 и подпись, раскладывает его в
   каталог состояния и перезапускает себя;
3. если после перезапуска сервер сообщил новую сборку (heartbeat) — берётся следующий; если нет за `TIMEOUT_S`, раскатка
   останавливается с предупреждением (rollout.failed), а агент при повторных неудачных запусках сам откатывается на
   установленную версию. Так некорректное обновление не выведет из строя весь парк.
"""
from __future__ import annotations

import hashlib
import threading
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common import bundle as agent_bundle
from lc_common import signing
from lc_coordinator import models as m
from lc_coordinator.models import AppSetting
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.workers import db_now

KEY = "agent_rollout"
TIMEOUT_S = 180.0
_lock = threading.Lock()
_cache: tuple[bytes, str, str] | None = None
_source_dirs: dict | None = None


def configure_sources(source_dirs: dict | None) -> None:
    """Подмена каталогов с кодом агента (тесты, нестандартная установка); сбрасывает кэш."""
    global _source_dirs, _cache
    with _lock:
        _source_dirs, _cache = source_dirs, None


def package() -> tuple[bytes, str, str]:
    """(архив, build_id, sha256 архива) — собирается один раз на процесс."""
    global _cache
    with _lock:
        if _cache is None:
            data, build = agent_bundle.build_bundle(_source_dirs)
            _cache = (data, build, hashlib.sha256(data).hexdigest())
        return _cache


def state(s: Session) -> dict:
    row = s.get(AppSetting, KEY)
    st = dict(row.value) if row else {}
    st.setdefault("enabled", False)
    st.setdefault("current", None)
    st.setdefault("failed", [])
    st.setdefault("done", 0)
    return st


def _save(s: Session, st: dict) -> None:
    row = s.get(AppSetting, KEY)
    if row is None:
        s.add(AppSetting(key=KEY, value=st))
    else:
        row.value = st


def set_enabled(s: Session, enabled: bool, user=None, ip: str | None = None, reset_failures: bool = False) -> dict:
    st = state(s)
    st["enabled"] = enabled
    if enabled and reset_failures:
        st["failed"] = []
    if not enabled:
        st["current"] = None
    _save(s, st)
    audit(s, user=user, action="rollout.enable" if enabled else "rollout.disable", target_type="agents", ip=ip)
    emit_event(s, op="rollout.enable" if enabled else "rollout.disable",
               message="автообновление агентов " + ("включено" if enabled else "выключено"))
    return st


def status(s: Session) -> dict:
    _, build, sha = package()
    st = state(s)
    workers = [{"name": w.name, "status": w.status, "build_id": w.build_id, "up_to_date": w.build_id == build,
                "update_state": ((w.resources or {}).get("update_state"))}
               for w in s.scalars(select(m.Worker).order_by(m.Worker.name))]
    return {"enabled": st["enabled"], "target_build": build, "target_sha256": sha, "current": st["current"],
            "failed_builds": st["failed"], "updated_total": st["done"], "workers": workers,
            "outdated": sum(1 for w in workers if not w["up_to_date"] and w["status"] != "disabled")}


def update_for(s: Session, w: m.Worker, key: bytes | None) -> dict | None:
    """Поле `update` для heartbeat-ответа этого сервера (только выбранному на раскатку)."""
    st = state(s)
    cur = st.get("current")
    if not st["enabled"] or not cur or cur.get("worker_id") != str(w.id) or key is None:
        return None
    data, build, sha = package()
    if w.build_id == build or build in st["failed"]:
        return None
    return {"build": build, "sha256": sha, "size": len(data), "url": "/api/agent/package",
            "signature": signing.sign_blob(key, build, sha, len(data))}


def tick(s: Session, now: datetime | None = None, timeout_s: float | None = None) -> list[dict]:
    """Шаг раскатки (только лидер координатора)."""
    now = now or db_now(s)
    timeout_s = TIMEOUT_S if timeout_s is None else timeout_s
    st = state(s)
    if not st["enabled"]:
        return []
    _, build, _ = package()
    actions: list[dict] = []
    cur = st["current"]
    if cur:
        w = s.get(m.Worker, cur["worker_id"])
        if w is not None and w.build_id == build:
            st["current"], st["done"] = None, st["done"] + 1
            emit_event(s, op="rollout.done", worker_id=w.id, result="ok", message=f"{w.name}: агент обновлён до сборки {build}")
            actions.append({"action": "done", "worker": w.name})
        elif now.timestamp() - cur["since"] > timeout_s:
            st["current"], st["enabled"] = None, False
            st["failed"] = sorted(set(st["failed"]) | {build})
            emit_event(s, level="ALERT", op="rollout.failed", worker_id=w.id if w else None, result="failed",
                       error_code="rollout_timeout",
                       message=f"раскатка остановлена: {w.name if w else cur['worker_id']} не вернулся на сборке {build}")
            actions.append({"action": "failed", "worker": w.name if w else None})
    if st["current"] is None and st["enabled"]:
        leased = {r[0] for r in s.execute(select(m.RangeChunk.leased_by).where(m.RangeChunk.status == "leased")).all()}
        outdated = [w for w in s.scalars(select(m.Worker).where(m.Worker.status == "online").order_by(m.Worker.name))
                    if w.build_id != build and w.build_id is not None]
        if outdated:
            pick = next((w for w in outdated if w.id not in leased), outdated[0])
            st["current"] = {"worker_id": str(pick.id), "since": now.timestamp(), "build": build}
            emit_event(s, op="rollout.start", worker_id=pick.id, result="started",
                       message=f"раскатка: обновляется {pick.name} ({pick.build_id} -> {build})")
            actions.append({"action": "start", "worker": pick.name})
    _save(s, st)
    return actions
