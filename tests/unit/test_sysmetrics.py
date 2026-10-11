import time

from lc_agent import sysmetrics

KEYS = {"cpu_percent", "load1", "ram_total", "ram_used", "swap_used", "disk_total", "disk_free", "disk_read_bps",
        "disk_write_bps", "net_in_bps", "net_out_bps", "open_files", "connections", "agent_uptime_s"}


def test_two_samples_have_nonnegative_rates(tmp_path):
    a = sysmetrics.collect(tmp_path)
    time.sleep(0.05)
    b = sysmetrics.collect(tmp_path, a)
    d = b.to_dict()
    assert set(d) == KEYS
    for k in ("disk_read_bps", "disk_write_bps", "net_in_bps", "net_out_bps"):
        assert d[k] is None or d[k] >= 0
    assert b.disk_free <= b.disk_total and b.ram_used <= b.ram_total
    assert b.agent_uptime_s >= a.agent_uptime_s


def test_first_sample_has_no_rates(tmp_path):
    d = sysmetrics.collect(tmp_path).to_dict()
    assert d["net_in_bps"] is None and d["disk_read_bps"] is None


def test_missing_psutil_features_do_not_raise(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AttributeError("not supported")

    monkeypatch.setattr(sysmetrics.psutil, "swap_memory", boom)
    monkeypatch.setattr(sysmetrics.psutil, "disk_io_counters", boom)
    monkeypatch.delattr(sysmetrics.os, "getloadavg", raising=False)
    s = sysmetrics.collect(tmp_path)
    assert s.swap_used is None and s.load1 is not None or s.load1 is None  # без исключений
    assert set(s.to_dict()) == KEYS
