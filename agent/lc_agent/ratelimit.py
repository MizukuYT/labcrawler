"""Ограничение частоты запросов и параллелизма (раздел 9).

- TokenBucket          — ограничение rps (резервирование токенов, честная очередь ожидания);
- AdaptiveLimiter      — AIMD: при росте 429/5xx ставка снижается вдвое, при спокойствии — возвращается;
                         уважает Retry-After (пауза всего лимитера);
- DynamicLimiter       — ограничитель числа одновременных операций с изменяемым пределом (потоки/соединения);
- Limiters             — комплект: раздельные лимиты для проверок и загрузок + соединения.
Увеличение числа потоков не меняет rps-лимиты.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class TokenBucket:
    def __init__(self, rate: float, burst: float | None = None, clock: Clock = time.monotonic,
                 sleep: Sleep = asyncio.sleep):
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self.rate = float(rate)
        self.burst = float(burst if burst is not None else max(1.0, rate))
        self.clock, self.sleep = clock, sleep
        self.tokens = self.burst
        self.last = clock()
        self.blocked_until = 0.0

    def _refill(self) -> None:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now

    def set_rate(self, rate: float) -> None:
        self._refill()
        self.rate = float(rate)
        self.burst = max(1.0, self.rate) if self.burst <= self.rate * 1.0001 + 1 else self.burst
        self.tokens = min(self.tokens, self.burst)

    def pause_until(self, ts: float) -> None:
        self.blocked_until = max(self.blocked_until, ts)

    async def acquire(self, n: float = 1.0) -> None:
        self._refill()
        self.tokens -= n                      # резервируем сразу: ожидающие выстраиваются по очереди
        wait = 0.0
        if self.tokens < 0:
            wait = -self.tokens / self.rate
        now = self.clock()
        if self.blocked_until > now:
            wait = max(wait, self.blocked_until - now)
        if wait > 0:
            await self.sleep(wait)


class AdaptiveLimiter:
    def __init__(self, base_rate: float, min_rate: float | None = None, window_s: float = 30.0,
                 bad_ratio: float = 0.10, min_samples: int = 5, clock: Clock = time.monotonic,
                 sleep: Sleep = asyncio.sleep):
        self.base_rate = float(base_rate)
        self.min_rate = float(min_rate if min_rate is not None else max(0.05, base_rate / 50))
        self.window_s, self.bad_ratio, self.min_samples = window_s, bad_ratio, min_samples
        self.clock = clock
        self.bucket = TokenBucket(base_rate, clock=clock, sleep=sleep)
        self.samples: deque[tuple[float, bool]] = deque()
        self.last_cut = -1e18
        self.last_ok_check = clock()
        self.cuts = 0

    @property
    def rate(self) -> float:
        return self.bucket.rate

    def set_base_rate(self, r: float) -> None:
        degraded = self.rate < self.base_rate - 1e-9
        self.base_rate = float(r)
        self.min_rate = min(self.min_rate, self.base_rate)
        self.bucket.set_rate(min(self.rate, r) if degraded else r)

    def _trim(self, now: float) -> None:
        while self.samples and now - self.samples[0][0] > self.window_s:
            self.samples.popleft()

    def record(self, status: int | None) -> None:
        """status=None — сетевая ошибка/таймаут (считается как плохой исход)."""
        now = self.clock()
        bad = status is None or status == 429 or 500 <= status < 600
        self.samples.append((now, bad))
        self._trim(now)
        n = len(self.samples)
        if n >= self.min_samples and now - self.last_cut >= self.window_s / 3:
            if sum(1 for _, b in self.samples if b) / n > self.bad_ratio:
                self.bucket.set_rate(max(self.min_rate, self.rate * 0.5))
                self.last_cut = now
                self.last_ok_check = now
                self.cuts += 1
                self.samples.clear()

    def pause_for(self, seconds: float) -> None:
        """Retry-After: приостановить все запросы этого лимитера."""
        self.bucket.pause_until(self.clock() + max(0.0, seconds))

    def _maybe_recover(self) -> None:
        now = self.clock()
        if self.rate < self.base_rate and now - self.last_ok_check >= self.window_s:
            self._trim(now)
            if not any(b for _, b in self.samples):
                self.bucket.set_rate(min(self.base_rate, self.rate + 0.2 * self.base_rate))
            self.last_ok_check = now

    async def acquire(self) -> None:
        self._maybe_recover()
        await self.bucket.acquire()


class DynamicLimiter:
    """Семафор с изменяемым пределом (число потоков/соединений можно менять на лету)."""

    def __init__(self, limit: int):
        self._limit = max(1, int(limit))
        self._active = 0
        self._cond = asyncio.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        return self._active

    async def set_limit(self, n: int) -> None:
        async with self._cond:
            self._limit = max(1, int(n))
            self._cond.notify_all()

    async def acquire(self) -> None:
        async with self._cond:
            await self._cond.wait_for(lambda: self._active < self._limit)
            self._active += 1

    async def release(self) -> None:
        async with self._cond:
            self._active -= 1
            self._cond.notify_all()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        await self.release()


class ByteRateLimiter:
    """Общий ограничитель скорости загрузок в байт/с (раздел 24: управление пропускной способностью).

    `rate=None` — без ограничения. Доля скорости приходит от координатора (`bandwidth_bps`) и меняется на лету;
    все параллельные загрузки агента делят один «ведёрко» токенов, поэтому суммарная скорость не превышает долю.
    """

    MIN_BURST = 64 * 1024

    def __init__(self, rate: float | None = None, clock: Clock = time.monotonic, sleep: Sleep = asyncio.sleep):
        self.clock, self.sleep = clock, sleep
        self.rate: float | None = None
        self.burst = float(self.MIN_BURST)
        self.tokens = 0.0
        self.last = clock()
        self.total = 0                # всего пропущено байт (метрика)
        self.set_rate(rate)

    def _refill(self) -> None:
        now = self.clock()
        if self.rate:
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now

    def set_rate(self, bps: float | None) -> None:
        self._refill()
        self.rate = float(bps) if bps and bps > 0 else None
        if self.rate:
            self.burst = max(float(self.MIN_BURST), self.rate * 0.25)       # не более ~0,25 с «задолженности»
            self.tokens = min(max(self.tokens, 0.0), self.burst) if self.tokens > 0 else 0.0

    async def throttle(self, n: int) -> None:
        self.total += n
        if self.rate is None:
            return
        self._refill()
        self.tokens -= n
        if self.tokens < 0:
            await self.sleep(-self.tokens / self.rate)


@dataclass
class Limiters:
    check: AdaptiveLimiter
    download: AdaptiveLimiter
    conns: DynamicLimiter
    bandwidth: ByteRateLimiter = field(default_factory=ByteRateLimiter)

    @classmethod
    def create(cls, check_rps: float, download_rps: float, max_connections: int = 64, **kw) -> "Limiters":
        return cls(AdaptiveLimiter(check_rps, **kw), AdaptiveLimiter(download_rps, **kw), DynamicLimiter(max_connections))

    def apply_desired(self, d: dict) -> None:
        """Применить rate_share/ограничения из ответа координатора. Число потоков на rps не влияет."""
        if d.get("rate_share"):
            self.check.set_base_rate(d["rate_share"])
        if d.get("download_rate_share"):
            self.download.set_base_rate(d["download_rate_share"])
        self.bandwidth.set_rate(d.get("bandwidth_bps"))       # None — ограничение снято
