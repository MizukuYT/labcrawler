import pytest

from lc_coordinator.services.balancer import Policy, WorkerSnapshot, can_lease


def snap(**kw):
    return WorkerSnapshot(**kw)


def test_ok():
    assert can_lease(snap(free_disk_gb=100, min_free_gb=20, cpu=10, ram_pct=30)).allowed


@pytest.mark.parametrize(
    "kw,reason",
    [
        (dict(free_disk_gb=4.9, min_free_gb=5), "low_disk"),                     # критерий 9
        (dict(cpu=95), "overloaded"),
        (dict(ram_pct=91), "overloaded"),
        (dict(window_requests=40, window_errors=30), "error_storm"),
        (dict(active_chunks=2), "no_threads"),
        (dict(active_chunks=1, free_threads=0), "no_threads"),
    ],
)
def test_denials(kw, reason):
    d = can_lease(snap(**kw))
    assert not d.allowed and d.reason == reason


def test_unknown_disk_with_reserve_is_denied():
    assert can_lease(snap(min_free_gb=5)).reason == "disk_unknown"
    assert can_lease(snap(min_free_gb=0)).allowed          # резерв не задан — неизвестность не мешает


def test_few_requests_do_not_trigger_error_storm():
    assert can_lease(snap(window_requests=5, window_errors=5)).allowed


def test_prefetch_allowed_with_free_threads_unknown():
    assert can_lease(snap(active_chunks=1)).allowed       # один текущий блок + один про запас


def test_low_disk_takes_priority_over_others():
    d = can_lease(snap(free_disk_gb=1, min_free_gb=5, cpu=99, active_chunks=5))
    assert d.reason == "low_disk"


def test_download_backlog_policy():
    d = can_lease(snap(active_downloads=10), Policy(max_active_downloads=10))
    assert d.reason == "download_backlog"
