"""Управление пропускной способностью: справедливое деление, AIMD, ограничитель байтов/с (раздел 24, п. 12)."""
import asyncio
from types import SimpleNamespace

import pytest
from hypothesis import given, strategies as st

from lc_agent.ratelimit import ByteRateLimiter
from lc_coordinator.services import bandwidth as bw


def test_fair_shares_equal_when_everyone_wants_more():
    s = bw.fair_shares(90, {"a": None, "b": None, "c": None})
    assert s == {"a": 30, "b": 30, "c": 30}


def test_fair_shares_gives_slack_to_the_hungry():
    s = bw.fair_shares(100, {"a": None, "b": 10, "c": None})
    assert s["b"] == 10 and s["a"] == s["c"] == 45


def test_fair_shares_all_modest_leaves_unused():
    s = bw.fair_shares(100, {"a": 10, "b": 20})
    assert s == {"a": 10, "b": 20}


@given(cap=st.floats(1, 1e9), demands=st.dictionaries(st.text(min_size=1, max_size=3),
                                                      st.one_of(st.none(), st.floats(0, 1e9)), min_size=1, max_size=8))
def test_fair_shares_invariants(cap, demands):
    s = bw.fair_shares(cap, demands)
    assert sum(s.values()) <= cap * (1 + 1e-9)                              # потолок не превышен
    for w, d in demands.items():
        assert s[w] >= -1e-9
        if d is not None:
            assert s[w] <= d + 1e-6                                          # не больше потребности


def worker(r429=0, req=100, err=0, bps=0.0):
    return SimpleNamespace(resources={"metrics": {"window_requests": req, "window_429": r429, "window_errors": err,
                                                  "download_bps": bps}})


CFG = {"limit_mbps": 80, "auto": True, "min_mbps": 8}
CEIL = 80 * bw.MBIT


def test_manual_cap_is_ceiling_and_stateless():
    cap, st_ = bw.effective_cap({"limit_mbps": 40}, {}, [worker()], 0)
    assert cap == 40 * bw.MBIT and st_ == {}


def test_aimd_decreases_on_429_and_respects_floor():
    cap, state = bw.effective_cap(CFG, {}, [worker(r429=20)], 100)
    assert cap == pytest.approx(CEIL * 0.7)
    for t in range(1, 30):
        cap, state = bw.effective_cap(CFG, state, [worker(r429=20)], 100 + t)
    assert cap == pytest.approx(8 * bw.MBIT)                                 # не ниже min_mbps


def test_aimd_decreases_on_error_storm():
    cap, _ = bw.effective_cap(CFG, {}, [worker(err=40)], 5)
    assert cap < CEIL


def test_aimd_recovers_only_after_calm_and_when_channel_is_busy():
    cap, state = bw.effective_cap(CFG, {}, [worker(r429=20)], 100)          # снижение
    busy = [worker(bps=cap)]
    c1, s1 = bw.effective_cap(CFG, state, busy, 110)                         # 10 с спокойствия: рано
    assert c1 == cap
    c2, s2 = bw.effective_cap(CFG, s1, busy, 100 + bw.CALM_S + 1)           # 30 с: растём на 10 %
    assert c2 == pytest.approx(cap * bw.INCREASE)
    idle = [worker(bps=0.0)]
    c3, _ = bw.effective_cap(CFG, s2, idle, 100 + 2 * bw.CALM_S + 2)         # канал не загружен: не наращиваем
    assert c3 == c2
    cc, ss = c2, s2
    for t in range(1, 60):
        cc, ss = bw.effective_cap(CFG, ss, [worker(bps=cc)], 140 + 31 * t)
    assert cc == pytest.approx(CEIL)                                         # потолок задания не превышается


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.slept = 0.0

    def now(self):
        return self.t

    async def sleep(self, s):
        self.slept += s
        self.t += s


async def test_byte_limiter_unlimited_does_not_wait():
    c = FakeClock()
    lim = ByteRateLimiter(None, clock=c.now, sleep=c.sleep)
    await lim.throttle(10 ** 9)
    assert c.slept == 0 and lim.total == 10 ** 9


async def test_byte_limiter_holds_average_rate():
    c = FakeClock()
    lim = ByteRateLimiter(1_000_000, clock=c.now, sleep=c.sleep)             # 1 МБ/с
    for _ in range(100):
        await lim.throttle(64 * 1024)
    rate = lim.total / c.t
    assert 0.9e6 <= rate <= 1.15e6, rate


async def test_byte_limiter_rate_change_on_the_fly():
    c = FakeClock()
    lim = ByteRateLimiter(1_000_000, clock=c.now, sleep=c.sleep)
    for _ in range(20):
        await lim.throttle(64 * 1024)
    lim.set_rate(None)
    before = c.t
    await lim.throttle(50 * 1024 * 1024)
    assert c.t == before                                                     # ограничение снято
    lim.set_rate(250_000)
    t0, n0 = c.t, lim.total
    for _ in range(40):
        await lim.throttle(64 * 1024)
    assert 0.85 * 250_000 <= (lim.total - n0) / (c.t - t0) <= 1.2 * 250_000


async def test_byte_limiter_is_shared_between_concurrent_downloads():
    lim = ByteRateLimiter(2_000_000)
    t0 = asyncio.get_event_loop().time()

    async def dl():
        for _ in range(30):
            await lim.throttle(64 * 1024)

    await asyncio.gather(*(dl() for _ in range(4)))                          # 4 x 1,9 МБ = 7,9 МБ при 2 МБ/с
    el = asyncio.get_event_loop().time() - t0
    assert 3.0 <= el <= 5.5, el
