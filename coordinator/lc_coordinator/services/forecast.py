"""Прогноз заполнения дисков (раздел 24).

По истории метрики свободного места сервера (метод наименьших квадратов за последние минуты) оценивается скорость
расходования и время до исчерпания резерва `min_free_space_gb` и до полного заполнения. Достоверность — коэффициент
детерминации R². Прогноз попадает в API/интерфейс, открывает предупреждение `disk_forecast`, а при очень близком
исчерпании (< `deny_s`) и высокой достоверности — приостанавливает выдачу новых блоков (до того, как диск переполнится).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m

WINDOW = timedelta(minutes=10)
MIN_POINTS, MIN_SPAN_S = 6, 45.0
ALERT_S = 3600.0               # предупреждение, если резерв будет исчерпан быстрее
DENY_S = 90.0                  # не выдавать новые блоки, если резерв будет исчерпан быстрее
MIN_R2_DENY = 0.8


@dataclass
class Forecast:
    free_bytes: float
    slope_bps: float                  # < 0 — место убывает
    r2: float
    eta_reserve_s: float | None       # до достижения резерва
    eta_full_s: float | None          # до полного заполнения
    points: int

    def to_dict(self) -> dict:
        return asdict(self)


def linear_fit(points: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(наклон, свободный член, R²) для МНК по точкам (t, y)."""
    n = len(points)
    mx = sum(t for t, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((t - mx) ** 2 for t, _ in points)
    sxy = sum((t - mx) * (y - my) for t, y in points)
    slope = sxy / sxx if sxx else 0.0
    icpt = my - slope * mx
    ss_tot = sum((y - my) ** 2 for _, y in points)
    ss_res = sum((y - (icpt + slope * t)) ** 2 for t, y in points)
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0
    return slope, icpt, r2


def compute(points: list[tuple[float, float]], reserve_bytes: float = 0.0) -> Forecast | None:
    """points: [(секунды, свободно байт)] по возрастанию времени. None — данных мало."""
    if len(points) < MIN_POINTS or points[-1][0] - points[0][0] < MIN_SPAN_S:
        return None
    slope, icpt, r2 = linear_fit(points)
    t_last = points[-1][0]
    free_now = icpt + slope * t_last
    free_now = max(0.0, free_now if abs(free_now - points[-1][1]) < 0.1 * max(points[-1][1], 1.0) else points[-1][1])
    eta_res = eta_full = None
    if slope < -1.0:                                  # убывает быстрее 1 байта/с
        eta_full = free_now / -slope
        eta_res = max(0.0, (free_now - reserve_bytes) / -slope)
    return Forecast(free_now, slope, max(0.0, r2), eta_res, eta_full, len(points))


def for_worker(s: Session, w: m.Worker, now: datetime) -> Forecast | None:
    rows = s.execute(select(m.WorkerMetric.ts, m.WorkerMetric.disk_free).where(
        m.WorkerMetric.worker_id == w.id, m.WorkerMetric.ts >= now - WINDOW, m.WorkerMetric.disk_free.is_not(None))
        .order_by(m.WorkerMetric.id)).all()
    if not rows:
        return None
    t0 = rows[0].ts
    pts = [((r.ts - t0).total_seconds(), float(r.disk_free)) for r in rows]
    return compute(pts, (w.min_free_space_gb or 0.0) * 1024 ** 3)


def should_deny(f: Forecast | None, deny_s: float = DENY_S) -> bool:
    return bool(f and f.eta_reserve_s is not None and f.eta_reserve_s < deny_s and f.r2 >= MIN_R2_DENY)


def should_alert(f: Forecast | None, alert_s: float = ALERT_S) -> bool:
    return bool(f and f.eta_reserve_s is not None and f.eta_reserve_s < alert_s and f.r2 >= 0.5)
