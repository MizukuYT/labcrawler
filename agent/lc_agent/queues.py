"""Очереди агента (раздел 24: раздельные очереди проверки и скачивания).

Проверки идут через пул потоков `threads` (очередь — ещё не проверенные ID арендованных блоков), загрузки — через свою
очередь `WorkQueue` с независимым пулом из `download_threads` рабочих. Так долгие загрузки не отнимают потоки у проверок и
наоборот; длина и возраст очереди загрузок передаются координатору (backpressure: при росте очереди новые блоки не
выдаются) и показываются в интерфейсе.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Callable


class WorkQueue:
    """FIFO-очередь с замером возраста и возможностью менять число рабочих на лету."""

    def __init__(self) -> None:
        self._q: deque[tuple[float, Any]] = deque()
        self._cond = asyncio.Condition()
        self.workers = 0                  # сколько рабочих сейчас запущено
        self.inflight = 0                 # выполняется прямо сейчас

    async def put(self, item: Any) -> None:
        async with self._cond:
            self._q.append((time.monotonic(), item))
            self._cond.notify()

    async def put_front(self, item: Any) -> None:
        async with self._cond:
            self._q.appendleft((time.monotonic(), item))
            self._cond.notify()

    async def get(self) -> tuple[float, Any]:
        async with self._cond:
            await self._cond.wait_for(lambda: bool(self._q))
            return self._q.popleft()

    def qsize(self) -> int:
        return sum(1 for _, it in self._q if it is not None)

    def oldest_age(self) -> float:
        for t, it in self._q:
            if it is not None:
                return time.monotonic() - t
        return 0.0

    def drop(self, pred: Callable[[Any], bool]) -> int:
        keep = deque(x for x in self._q if x[1] is None or not pred(x[1]))
        n = len(self._q) - len(keep)
        self._q = keep
        return n
