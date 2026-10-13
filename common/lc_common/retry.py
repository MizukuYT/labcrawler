"""Повторные попытки и классификация HTTP-статусов (разделы 7, 9).

retry_delay = min(max_delay, base_delay * 2^attempt) + jitter
"""
from __future__ import annotations

import random
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Literal

StatusClass = Literal["ok", "not_found", "forbidden", "rate_limited", "retryable", "fatal"]

_rnd = random.Random()


def retry_delay(
    attempt: int,
    base: float,
    max_delay: float,
    rng: random.Random | None = None,
    jitter_ratio: float = 0.25,
) -> float:
    attempt = max(0, attempt)
    # 2**attempt для больших attempt огромно: сначала отсекаем по max_delay
    if attempt >= 64:
        delay = max_delay
    else:
        delay = min(max_delay, base * (2 ** attempt))
    jitter = (rng or _rnd).uniform(0, delay * jitter_ratio) if jitter_ratio > 0 else 0.0
    return delay + jitter


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Retry-After: секунды или HTTP-date -> секунды ожидания (>= 0) либо None."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if re.fullmatch(r"[0-9]+", v):
        return float(int(v))
    try:
        dt = parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (dt - now).total_seconds())


def classify_status(code: int) -> StatusClass:
    if 200 <= code < 300:
        return "ok"
    if code == 404:
        return "not_found"
    if code in (401, 402, 403, 407, 451):  # доступ запрещён/платный/требует авторизации/ограничен по закону: без обходов
        return "forbidden"
    if code == 429:
        return "rate_limited"
    if code in (500, 502, 503, 504):
        return "retryable"
    return "fatal"
