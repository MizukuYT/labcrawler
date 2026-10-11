import pytest

from lc_common.progress import EwmaRate, eta_seconds, progress_ratio


def test_progress_ratio():
    assert progress_ratio(50, 200) == 0.25
    assert progress_ratio(0, 0) == 1.0
    assert progress_ratio(5, None) is None
    assert progress_ratio(300, 200) == 1.0


def test_eta():
    assert eta_seconds(100, 10) == 10
    assert eta_seconds(None, 10) is None  # бесконечный диапазон
    assert eta_seconds(100, 0) is None
    assert eta_seconds(0, 5) == 0


def test_ewma_converges():
    r = EwmaRate(0.3)
    for _ in range(60):
        r.update(50, 1.0)
    assert r.value == pytest.approx(50, rel=0.01)
    r.update(50, 0)  # dt=0 игнорируется
    assert r.value == pytest.approx(50, rel=0.01)
