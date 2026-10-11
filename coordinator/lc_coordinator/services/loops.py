"""Фоновые процессы координатора: возврат аренд, офлайн-серверы, предупреждения, условия остановки (раздел 5.1)."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_common.states import JobState
from lc_coordinator import models as m
from lc_coordinator.db import session_scope
from lc_coordinator.services import alerts, leasing, metrics, stopconds
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import workers as wsvc

log = get_logger(component="coordinator")


def tick_fast(boot_time: datetime) -> dict:
    """Каждые ~5 с: аренды, офлайн-серверы, pausing/stopping, условия остановки."""
    out = {}
    with session_scope() as s:
        out["reaped"] = leasing.reap_expired(s)
        out["offline"] = wsvc.mark_offline(s)
        for job in s.scalars(select(m.Job).where(m.Job.state.in_((JobState.pausing.value, JobState.stopping.value)))):
            jobsvc.settle(s, job)
        out["stopped"] = stopconds.apply(s, wsvc.db_now(s), boot_time)
    return out


def tick_alerts() -> int:
    with session_scope() as s:
        return alerts.evaluate(s)


def tick_prune() -> int:
    with session_scope() as s:
        return metrics.prune(s)


class Background:
    def __init__(self, fast_s: float = 5.0, alerts_s: float = 10.0, prune_s: float = 3600.0):
        self.fast_s, self.alerts_s, self.prune_s = fast_s, alerts_s, prune_s
        self.tasks: list[asyncio.Task] = []
        self.boot_time = datetime.now(timezone.utc)
        self.db_ok = True
        self.last_error: str | None = None

    async def _loop(self, name: str, interval: float, fn) -> None:
        while True:
            try:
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
        try:
            await asyncio.to_thread(self._recover)
        except Exception as e:  # noqa: BLE001
            log.warning("восстановление при старте отложено (БД недоступна?)", op="recover", error_code=type(e).__name__)
        self.tasks = [
            asyncio.create_task(self._loop("fast", self.fast_s, lambda: tick_fast(self.boot_time))),
            asyncio.create_task(self._loop("alerts", self.alerts_s, tick_alerts)),
            asyncio.create_task(self._loop("prune", self.prune_s, tick_prune)),
        ]

    @staticmethod
    def _recover() -> None:
        with session_scope() as s:
            stopconds.recover_on_startup(s)

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
