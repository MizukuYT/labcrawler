import asyncio

import pytest

from lc_agent.ratelimit import AdaptiveLimiter, DynamicLimiter, Limiters, TokenBucket


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.slept = 0.0

    def clock(self):
        return self.t

    async def sleep(self, d):
        self.slept += d
        self.t += d


@pytest.fixture()
def ft():
    return FakeTime()


async def test_bucket_burst_then_wait(ft):
    b = TokenBucket(10, 10, clock=ft.clock, sleep=ft.sleep)
    for _ in range(10):
        await b.acquire()
    assert ft.slept == 0
    await b.acquire()
    assert ft.slept == pytest.approx(0.1, abs=1e-6)


async def test_bucket_sustained_rate(ft):
    b = TokenBucket(5, 1, clock=ft.clock, sleep=ft.sleep)
    t0 = ft.t
    for _ in range(51):
        await b.acquire()
    assert (ft.t - t0) == pytest.approx(10.0, rel=0.05)      # 50 запросов / 5 rps


async def test_pause_until_blocks(ft):
    b = TokenBucket(100, 100, clock=ft.clock, sleep=ft.sleep)
    b.pause_until(ft.t + 7)
    await b.acquire()
    assert ft.slept == pytest.approx(7)


async def test_storm_of_429_cuts_rate(ft):
    lim = AdaptiveLimiter(10, window_s=30, clock=ft.clock, sleep=ft.sleep)
    for _ in range(20):
        lim.record(429)
    assert lim.rate <= 5 and lim.cuts >= 1


async def test_5xx_and_network_errors_count_as_bad(ft):
    lim = AdaptiveLimiter(10, clock=ft.clock, sleep=ft.sleep)
    for s in (503, None, 500, 502, 504):
        lim.record(s)
    assert lim.rate == 5


async def test_few_errors_do_not_cut(ft):
    lim = AdaptiveLimiter(10, clock=ft.clock, sleep=ft.sleep)
    for _ in range(95):
        lim.record(404)
    for _ in range(5):
        lim.record(500)
    assert lim.rate == 10                                 # 5% < порога 10%


async def test_recovers_after_quiet_windows(ft):
    lim = AdaptiveLimiter(10, window_s=30, clock=ft.clock, sleep=ft.sleep)
    for _ in range(10):
        lim.record(429)
    assert lim.rate == 5
    for _ in range(3):
        ft.t += 31
        lim.record(200)
        await lim.acquire()
    assert lim.rate == 10


async def test_never_below_min_rate(ft):
    lim = AdaptiveLimiter(10, min_rate=1, window_s=30, clock=ft.clock, sleep=ft.sleep)
    for _ in range(30):
        ft.t += 11
        for _ in range(5):
            lim.record(429)
    assert lim.rate == 1


async def test_retry_after_pauses_everything(ft):
    lim = AdaptiveLimiter(100, clock=ft.clock, sleep=ft.sleep)
    lim.pause_for(7)
    await lim.acquire()
    assert ft.slept == pytest.approx(7)


async def test_threads_change_does_not_change_rps():
    lims = Limiters.create(check_rps=10, download_rps=2)
    threads = DynamicLimiter(8)
    await threads.set_limit(64)
    assert threads.limit == 64 and lims.check.rate == 10     # рост потоков не отключает лимит rps
    lims.apply_desired({"rate_share": 3.0, "download_rate_share": 1.0})
    assert lims.check.rate == 3.0 and lims.download.rate == 1.0


async def test_set_base_rate_keeps_degraded_state(ft):
    lim = AdaptiveLimiter(10, clock=ft.clock, sleep=ft.sleep)
    for _ in range(5):
        lim.record(429)
    assert lim.rate == 5
    lim.set_base_rate(20)                                  # конфиг изменился, но сервис ещё «болеет»
    assert lim.rate == 5 and lim.base_rate == 20


async def test_dynamic_limiter_resizes_live():
    d = DynamicLimiter(2)
    running, peak = 0, 0

    async def work():
        nonlocal running, peak
        async with d:
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1

    await asyncio.gather(*[work() for _ in range(10)])
    assert peak == 2
    peak = 0
    await d.set_limit(5)
    await asyncio.gather(*[work() for _ in range(10)])
    assert peak == 5
