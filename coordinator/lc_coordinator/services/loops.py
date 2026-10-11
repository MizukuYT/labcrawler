"""Фоновые процессы координатора: возврат аренд, офлайн-серверы, предупреждения, условия остановки (раздел 5.1),
а также контроллеры раздела 24: квоты, пропускная способность, автомасштабирование, раскатка обновлений, уведомления.

Режим высокой доступности: все периодические процессы, кроме сохранения спанов и отметки узла, выполняет только лидер
(см. services/ha.py). Если экземпляр запущен без выборов (тесты без кластера), он считает себя лидером.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy import select

from lc_common.logging import get_logger
from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.db import session_scope
from lc_coordinator.services import alerts, autoscale, bandwidth, leasing, metrics, notify, quotas, rollout, stopconds
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import tracing as tracesvc
from lc_coordinator.services import workers as wsvc

log = get_logger(component="coordinator")


def tick_fast(boot_time: datetime) -> dict:
    """Каждые ~5 с: аренды, офлайн-серверы, pausing/stopping, условия остановки, квоты."""
    out = {}
    with session_scope() as s:
        out["reaped"] = leasing.reap_expired(s)
        out["offline"] = wsvc.mark_offline(s)
        for job in s.scalars(select(m.Job).where(m.Job.state.in_((JobState.pausing.value, JobState.stopping.value)))):
            jobsvc.settle(s, job)
        out["stopped"] = stopconds.apply(s, wsvc.db_now(s), boot_time)
        out["quota"] = len(quotas.enforce_running(s))
    return out


def tick_alerts() -> int:
    with session_scope() as s:
        return alerts.evaluate(s)


def tick_prune() -> int:
    with session_scope() as s:
        return metrics.prune(s) + tracesvc.prune(s)


def tick_control(coordinator_url: str | None) -> dict:
    """Контроллеры: пропускная способность, автомасштабирование, раскатка обновлений агентов."""
    out = {}
    with session_scope() as s:
        out["bandwidth"] = bandwidth.evaluate(s)
    with session_scope() as s:
        out["autoscale"] = len(autoscale.evaluate(s, coordinator_url=coordinator_url))
    with session_scope() as s:
        out["rollout"] = len(rollout.tick(s))
    return out


def tick_notify(secrets) -> dict:
    with session_scope() as s:
        created = notify.collect(s)
    with session_scope() as s:
        res = notify.deliver(s, secrets)
    return {"created": created, **res}


class Background:
    def __init__(self, fast_s: float = 5.0, alerts_s: float = 10.0, prune_s: float = 3600.0, control_s: float = 5.0,
                 notify_s: float = 5.0, spans_s: float = 2.0, cluster_s: float = 3.0, cluster=None, traces=None,
                 secrets=None, coordinator_url: str | None = None):
        self.fast_s, self.alerts_s, self.prune_s = fast_s, alerts_s, prune_s
        self.control_s, self.notify_s, self.spans_s, self.cluster_s = control_s, notify_s, spans_s, cluster_s
        self.cluster, self.traces, self.secrets, self.coordinator_url = cluster, traces, secrets, coordinator_url
        self.tasks: list[asyncio.Task] = []
        self.boot_time = datetime.now(timezone.utc)
        self.db_ok = True
        self.last_error: str | None = None

    @property
    def is_leader(self) -> bool:
        return self.cluster is None or self.cluster.is_leader

    async def _loop(self, name: str, interval: float, fn, leader_only: bool = True) -> None:
        while True:
            try:
                if not leader_only or self.is_leader:
                    await asyncio.to_thread(fn)
                if not self.db_ok:
                    log.info("связь с БД восстановлена", op="db", result="ok")
                self.db_ok, self.last_error = True, None
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — недоступность БД не должна убивать процесс
                self.db_ok, self.last_error = False, type(e).__name__
                log.warning(f"фоновая задача {name} не выполнена", op=name, result="error", error_code=type(e).__name__)
            await asyncio.sleep(interval)

    async def start(self) -> None:
        if self.cluster is not None:
            await asyncio.to_thread(self.cluster.tick)        # лидер определён до первого тика
        try:
            await asyncio.to_thread(self._recover)
        except Exception as e:  # noqa: BLE001
            log.warning("восстановление при старте отложено (БД недоступна?)", op="recover", error_code=type(e).__name__)
        mk = asyncio.create_task
        self.tasks = [
            mk(self._loop("fast", self.fast_s, lambda: tick_fast(self.boot_time))),
            mk(self._loop("alerts", self.alerts_s, tick_alerts)),
            mk(self._loop("prune", self.prune_s, tick_prune)),
            mk(self._loop("control", self.control_s, lambda: tick_control(self.coordinator_url))),
        ]
        if self.secrets is not None:
            self.tasks.append(mk(self._loop("notify", self.notify_s, lambda: tick_notify(self.secrets))))
        if self.traces is not None:
            self.tasks.append(mk(self._loop("spans", self.spans_s, self.traces.flush, leader_only=False)))
        if self.cluster is not None:
            self.tasks.append(mk(self._loop("cluster", self.cluster_s, self.cluster.tick, leader_only=False)))

    def _recover(self) -> None:
        if not self.is_leader:
            return
        with session_scope() as s:
            stopconds.recover_on_startup(s)

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.traces is not None:
            try:
                await asyncio.to_thread(self.traces.flush)
            except Exception:  # noqa: BLE001
                pass
        if self.cluster is not None:
            await asyncio.to_thread(self.cluster.resign)      # освободить лидерство сразу, без ожидания таймаута

