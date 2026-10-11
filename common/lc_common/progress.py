"""Расчёт прогресса и оставшегося времени (раздел 11.1)."""
from __future__ import annotations


def progress_ratio(processed: int, total: int | None) -> float | None:
    """Доля 0..1; None для диапазона без верхней границы."""
    if total is None:
        return None
    if total <= 0:
        return 1.0
    return min(1.0, max(0.0, processed / total))


def eta_seconds(remaining: int | None, rate_per_s: float) -> float | None:
    """Оставшееся время; None (неопределённо) для бесконечного диапазона или нулевой скорости."""
    if remaining is None or rate_per_s <= 0:
        return None
    return max(0, remaining) / rate_per_s


class EwmaRate:
    """Экспоненциально сглаженная скорость (единиц в секунду)."""

    def __init__(self, alpha: float = 0.3):
        if not 0 < alpha <= 1:
            raise ValueError("alpha должен быть в (0, 1]")
        self.alpha = alpha
        self.value = 0.0
        self._init = False

    def update(self, count: float, dt: float) -> float:
        if dt <= 0:
            return self.value
        inst = count / dt
        if not self._init:
            self.value, self._init = inst, True
        else:
            self.value = self.alpha * inst + (1 - self.alpha) * self.value
        return self.value
