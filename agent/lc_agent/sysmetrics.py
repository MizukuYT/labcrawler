"""Технические метрики сервера (раздел 12): CPU, RAM/swap, диск, дисковый IO, сеть, load average,
открытые файлы, соединения, время работы агента."""
from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil

_START = time.monotonic()


@dataclass
class SysSample:
    ts: float
    cpu_percent: float | None = None
    load1: float | None = None
    ram_total: int | None = None
    ram_used: int | None = None
    swap_used: int | None = None
    disk_total: int | None = None
    disk_free: int | None = None
    disk_read_bps: float | None = None
    disk_write_bps: float | None = None
    net_in_bps: float | None = None
    net_out_bps: float | None = None
    open_files: int | None = None
    connections: int | None = None
    agent_uptime_s: float | None = None
    _disk_r: int = 0
    _disk_w: int = 0
    _net_in: int = 0
    _net_out: int = 0

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if not k.startswith("_") and k != "ts"}


def _safe(fn, default=None):
    try:
        return fn()
    except (OSError, AttributeError, NotImplementedError, psutil.Error):
        return default


def _load1() -> float | None:
    if hasattr(os, "getloadavg"):
        return _safe(lambda: os.getloadavg()[0])
    # Windows: аппроксимация через загрузку процессора, нормированную на число ядер
    cpu = _safe(lambda: psutil.cpu_percent(interval=None))
    n = psutil.cpu_count() or 1
    return None if cpu is None else round(cpu / 100 * n, 2)


def collect(storage_path: Path | str, prev: SysSample | None = None, proc: psutil.Process | None = None) -> SysSample:
    now = time.monotonic()
    s = SysSample(ts=now, agent_uptime_s=now - _START)
    s.cpu_percent = _safe(lambda: psutil.cpu_percent(interval=None))
    s.load1 = _load1()
    vm = _safe(psutil.virtual_memory)
    if vm:
        s.ram_total, s.ram_used = vm.total, vm.used
    sw = _safe(psutil.swap_memory)
    if sw:
        s.swap_used = sw.used
    probe = Path(storage_path)
    while not probe.exists() and probe != probe.parent:   # каталог хранения ещё не создан: берём ближайший существующий
        probe = probe.parent
    du = _safe(lambda: psutil.disk_usage(str(probe)))
    if du:
        s.disk_total, s.disk_free = du.total, du.free
    io = _safe(psutil.disk_io_counters)
    if io:
        s._disk_r, s._disk_w = io.read_bytes, io.write_bytes
    net = _safe(psutil.net_io_counters)
    if net:
        s._net_in, s._net_out = net.bytes_recv, net.bytes_sent
    p = proc or _safe(psutil.Process)
    if p is not None:
        s.open_files = _safe(lambda: len(p.open_files()))
        s.connections = _safe(lambda: len(p.net_connections()) if hasattr(p, "net_connections") else len(p.connections()))
    if prev is not None and now > prev.ts:
        dt = now - prev.ts
        s.disk_read_bps = max(0.0, (s._disk_r - prev._disk_r) / dt)
        s.disk_write_bps = max(0.0, (s._disk_w - prev._disk_w) / dt)
        s.net_in_bps = max(0.0, (s._net_in - prev._net_in) / dt)
        s.net_out_bps = max(0.0, (s._net_out - prev._net_out) / dt)
    return s
