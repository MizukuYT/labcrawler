import random
from datetime import datetime, timedelta, timezone

import pytest

from lc_common.retry import classify_status, parse_retry_after, retry_delay

NOW = datetime(2026, 10, 11, 12, 0, 0, tzinfo=timezone.utc)


def test_exponential_without_jitter():
    assert retry_delay(0, 1, 60, jitter_ratio=0) == 1
    assert retry_delay(3, 1, 60, jitter_ratio=0) == 8
    assert retry_delay(10, 1, 60, jitter_ratio=0) == 60  # ограничено max_delay


def test_jitter_range_and_variation():
    rng = random.Random(1)
    vals = [retry_delay(3, 1, 60, rng=rng, jitter_ratio=0.25) for _ in range(200)]
    assert all(8 <= v <= 8 * 1.25 for v in vals)
    assert len(set(vals)) > 50  # синхронные повторы невозможны


def test_negative_attempt_is_zero():
    assert retry_delay(-5, 2, 60, jitter_ratio=0) == 2


def test_huge_attempt_does_not_overflow():
    assert retry_delay(100000, 1, 60, jitter_ratio=0) == 60


def test_retry_after_seconds():
    assert parse_retry_after("12", NOW) == 12
    assert parse_retry_after(" 0 ", NOW) == 0


def test_retry_after_http_date():
    when = (NOW + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(when, NOW) == 30
    past = (NOW - timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(past, NOW) == 0


@pytest.mark.parametrize("v", [None, "", "abc", "-5", "1.5e3x"])
def test_retry_after_garbage(v):
    assert parse_retry_after(v, NOW) is None


@pytest.mark.parametrize(
    "code,cls",
    [(200, "ok"), (204, "ok"), (404, "not_found"), (401, "forbidden"), (402, "forbidden"), (403, "forbidden"), (407, "forbidden"), (451, "forbidden"),
     (429, "rate_limited"), (500, "retryable"), (502, "retryable"), (503, "retryable"),
     (504, "retryable"), (400, "fatal"), (410, "fatal")],
)
def test_classify(code, cls):
    assert classify_status(code) == cls
