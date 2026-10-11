"""Автоматическое масштабирование агентов (раздел 24).

Горизонтальное масштабирование по прогнозу оставшегося времени: ETA = осталось ID / суммарная скорость активных серверов.
* ETA больше `scale_up_eta_s` — подключается резервный сервер (`standby: true`, агент уже зарегистрирован и ждёт);
  если резерва нет, а в конфигурации есть `provision`, координатор сам заводит запись сервера, выдаёт токен регистрации
  и просит внешний оркестратор (`hook_url`: docker/Kubernetes/облако) запустить агента с этим токеном;
* ETA меньше `scale_down_eta_s` — простаивающий динамически подключённый сервер возвращается в резерв
  (оркестратор получает `scale_down`); постоянные серверы (без `standby`) не отключаются никогда;
* между решениями выдерживается `cooldown_s`; число активных серверов ограничено `min_servers`/`max_servers`.
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Callable
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_coordinator import models as m
from lc_coordinator.models import AppSetting
from lc_coordinator.security import issue_enrollment_token
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.desired import refresh_desired
from lc_coordinator.services.workers import db_now

log = get_logger(component="autoscale")
Hook = Callable[[str, dict], bool]


def hook_allowed(url: str) -> bool:
    """Вызывать можно только хосты из LC_HOOK_ALLOWED_HOSTS (защита от обращения к произвольным адресам)."""
    allowed = {h.strip().lower() for h in os.environ.get("LC_HOOK_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return (urlparse(url).hostname or "").lower() in allowed


def post_hook(url: str, payload: dict) -> bool:
    if not hook_allowed(url):
        log.warning("hook_url не входит в LC_HOOK_ALLOWED_HOSTS", op="autoscale.hook", result="blocked")
        return False
    try:
        r = httpx.post(url, json=payload, timeout=5.0)
        return r.status_code < 300
    except httpx.HTTPError as e:
        log.warning("hook не отвечает", op="autoscale.hook", error_code=type(e).__name__)
        return False


def remaining_ids(s: Session, job: m.Job) -> int | None:
    """Сколько ID осталось обработать (None — предел неизвестен)."""
    jc = job.config.get("job", {}) or {}
    end = job.range_end
    for lim in (jc.get("max_id"),
                None if jc.get("stop_after_ids") is None else job.range_start + jc["stop_after_ids"] - 1):
        if lim is not None:
            end = lim if end is None else min(end, lim)
    if end is None:
        return None
    rest = max(0, end - job.next_start + 1)
    open_rest = s.scalar(select(func.coalesce(func.sum(m.RangeChunk.range_end - m.RangeChunk.next_id + 1), 0)).where(
        m.RangeChunk.job_id == job.id, m.RangeChunk.status.in_(("queued", "leased")))) or 0
    return int(rest + open_rest)


def _state(s: Session, job_id: int) -> dict:
    row = s.get(AppSetting, f"as:{job_id}")
    return dict(row.value) if row else {}


def _save(s: Session, job_id: int, st: dict) -> None:
    row = s.get(AppSetting, f"as:{job_id}")
    if row is None:
        s.add(AppSetting(key=f"as:{job_id}", value=st))
    else:
        row.value = st


def _rate(w: m.Worker) -> float:
    return ((w.resources or {}).get("metrics") or {}).get("ids_per_s") or 0.0


def evaluate(s: Session, now: datetime | None = None, hook: Hook | None = None,
             coordinator_url: str | None = None) -> list[dict]:
    """Один проход по заданиям; возвращает выполненные действия (для журнала и тестов)."""
    now = now or db_now(s)
    hook = hook or post_hook
    actions: list[dict] = []
    for job in s.scalars(select(m.Job).where(m.Job.state == "running")):
        cfg = (job.config.get("job", {}) or {}).get("autoscale") or {}
        if not cfg.get("enabled"):
            continue
        st = _state(s, job.id)
        if st.get("last_ts") and now.timestamp() - st["last_ts"] < float(cfg.get("cooldown_s", 30)):
            continue
        rows = s.execute(select(m.JobWorker, m.Worker).join(m.Worker, m.Worker.id == m.JobWorker.worker_id)
                         .where(m.JobWorker.job_id == job.id).order_by(m.Worker.name)).all()      # предсказуемый порядок выбора
        active = [(l, w) for l, w in rows if l.enabled and w.status == "online"]
        pool = [(l, w) for l, w in rows if l.standby and not l.enabled and w.status == "online"]
        pending = [(l, w) for l, w in rows if l.standby and l.enabled and w.status == "registered"]
        rest = remaining_ids(s, job)
        if rest is None or rest <= 0:
            continue
        rate = sum(_rate(w) for _, w in active)
        if not active and not pool:
            continue
        eta = (rest / rate) if rate > 0 else None
        mx = cfg.get("max_servers") or 10 ** 6
        n_active = len(active) + len(pending)
        act: dict | None = None
        if (eta is None and not active) or (eta is not None and eta > float(cfg.get("scale_up_eta_s", 300))):
            room = max(0, mx - n_active)
            take = min(int(cfg.get("step", 1)), room)
            if take > 0:
                for l, w in pool[:take]:
                    l.enabled = True
                    emit_event(s, level="INFO", op="autoscale.up", job_id=job.id, worker_id=w.id, result="enabled",
                               message=f"автомасштабирование: подключён {w.name} (ETA {eta:.0f} с)" if eta else
                               f"автомасштабирование: подключён {w.name}", data={"eta_s": eta, "rest": rest})
                    audit(s, user=None, actor="autoscale", action="autoscale.up", target_type="worker", target_id=w.id,
                          details={"job_id": job.id})
                    act = {"job_id": job.id, "action": "up", "worker": w.name, "eta_s": eta}
                    actions.append(act)
                short = take - len(pool[:take])
                prov = cfg.get("provision")
                if short > 0 and prov and cfg.get("hook_url") and not pending:
                    for _ in range(short):
                        actions.append(_provision(s, job, cfg, prov, hook, coordinator_url, eta))
                        act = actions[-1]
        elif eta is not None and eta < float(cfg.get("scale_down_eta_s", 30)) and len(active) > int(cfg.get("min_servers", 1)):
            leased = {r[0] for r in s.execute(select(m.RangeChunk.leased_by).where(
                m.RangeChunk.job_id == job.id, m.RangeChunk.status == "leased")).all()}
            idle = [(l, w) for l, w in active if l.standby and w.id not in leased]
            if idle:
                l, w = min(idle, key=lambda x: _rate(x[1]))
                l.enabled = False
                emit_event(s, level="INFO", op="autoscale.down", job_id=job.id, worker_id=w.id, result="standby",
                           message=f"автомасштабирование: {w.name} возвращён в резерв (ETA {eta:.0f} с)", data={"eta_s": eta})
                audit(s, user=None, actor="autoscale", action="autoscale.down", target_type="worker", target_id=w.id,
                      details={"job_id": job.id})
                act = {"job_id": job.id, "action": "down", "worker": w.name, "eta_s": eta}
                actions.append(act)
                if cfg.get("hook_url") and (w.name.startswith(((cfg.get("provision") or {}).get("name_prefix", "auto") + "-"))):
                    hook(cfg["hook_url"], {"event": "scale_down", "job_id": job.id, "server": w.name})
        if act:
            st["last_ts"] = now.timestamp()
            _save(s, job.id, st)
            s.flush()
            refresh_desired(s, job)
    return actions


def _provision(s: Session, job: m.Job, cfg: dict, prov: dict, hook: Hook, coordinator_url: str | None,
               eta: float | None) -> dict:
    """Завести запись нового сервера и попросить оркестратор запустить агента."""
    prefix = prov.get("name_prefix", "auto")
    n = (s.scalar(select(func.count()).select_from(m.Worker).where(m.Worker.name.like(f"{prefix}-%"))) or 0) + 1
    while s.scalars(select(m.Worker).where(m.Worker.name == f"{prefix}-{n}")).first():
        n += 1
    name = f"{prefix}-{n}"
    w = m.Worker(name=name, host=prov.get("host", "auto"), storage_path=prov.get("storage_path", "/data/videos"),
                 min_free_space_gb=prov.get("min_free_space_gb", 0), threads=prov.get("threads", 8), status="registered")
    s.add(w)
    s.flush()
    token = issue_enrollment_token(s, w)
    s.add(m.JobWorker(job_id=job.id, worker_id=w.id, threads=prov.get("threads", 8), standby=True, enabled=True))
    s.flush()
    ok = hook(cfg["hook_url"], {"event": "scale_up", "job_id": job.id, "server": name, "enrollment_token": token,
                                "coordinator_url": coordinator_url, "threads": prov.get("threads", 8),
                                "storage_path": prov.get("storage_path", "/data/videos")})
    emit_event(s, level="INFO" if ok else "WARNING", op="autoscale.provision", job_id=job.id, worker_id=w.id,
               result="requested" if ok else "hook_failed",
               message=f"автомасштабирование: запрошен новый агент {name}" if ok else
               f"автомасштабирование: оркестратор не принял запрос на {name}")
    audit(s, user=None, actor="autoscale", action="autoscale.provision", target_type="worker", target_id=w.id,
          details={"job_id": job.id, "ok": ok})
    return {"job_id": job.id, "action": "provision", "worker": name, "ok": ok, "eta_s": eta}
