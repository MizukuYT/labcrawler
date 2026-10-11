"""Прогноз заполнения дисков (раздел 24, п. 11)."""
import pytest

from lc_coordinator.services import forecast as fc

GIB = 1024 ** 3


def series(rate_bps, start=100 * GIB, n=20, step=10, noise=0.0):
    return [(i * step, start - rate_bps * i * step + (noise if i % 2 else -noise)) for i in range(n)]


def test_linear_fit_exact():
    slope, icpt, r2 = fc.linear_fit([(0, 10), (1, 8), (2, 6), (3, 4)])
    assert slope == pytest.approx(-2) and icpt == pytest.approx(10) and r2 == pytest.approx(1)


def test_declining_disk_gives_eta_to_reserve_and_to_full():
    f = fc.compute(series(10_000_000), reserve_bytes=20 * GIB)
    assert f.slope_bps == pytest.approx(-10_000_000, rel=1e-6) and f.r2 > 0.999
    free_now = 100 * GIB - 10_000_000 * 190
    assert f.eta_full_s == pytest.approx(free_now / 10_000_000, rel=1e-3)
    assert f.eta_reserve_s == pytest.approx((free_now - 20 * GIB) / 10_000_000, rel=1e-3)
    assert f.eta_reserve_s < f.eta_full_s


def test_stable_or_growing_disk_has_no_eta():
    assert fc.compute(series(0), reserve_bytes=GIB).eta_reserve_s is None
    assert fc.compute(series(-5_000_000), reserve_bytes=GIB).eta_reserve_s is None


def test_reserve_already_reached_gives_zero():
    f = fc.compute(series(1_000_000, start=GIB, n=10), reserve_bytes=50 * GIB)
    assert f.eta_reserve_s == 0.0


def test_not_enough_data_returns_none():
    assert fc.compute([]) is None
    assert fc.compute(series(1000, n=3)) is None
    assert fc.compute([(i, 5.0) for i in range(10)]) is None            # слишком короткий интервал (< 45 с)


def test_noise_lowers_confidence():
    clean = fc.compute(series(10_000_000), 0)
    noisy = fc.compute(series(1_000, noise=5 * GIB), 0)
    assert clean.r2 > 0.99 and noisy.r2 < 0.5


def test_deny_requires_both_closeness_and_confidence():
    close = fc.Forecast(10.0, -1e6, 0.99, 30.0, 40.0, 20)
    far = fc.Forecast(10.0, -1e6, 0.99, 5000.0, 6000.0, 20)
    unsure = fc.Forecast(10.0, -1e6, 0.4, 30.0, 40.0, 20)
    assert fc.should_deny(close) and not fc.should_deny(far) and not fc.should_deny(unsure) and not fc.should_deny(None)
    assert fc.should_alert(far) is False and fc.should_alert(fc.Forecast(1, -1, 0.9, 1800.0, 2000.0, 9))
    assert not fc.should_alert(unsure.__class__(1, -1, 0.1, 100.0, 200.0, 9))
