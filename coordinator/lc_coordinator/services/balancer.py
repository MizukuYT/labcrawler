"""Балансировка выдачи блоков (раздел 6.3, критерий 9).

Учитываются: свободные потоки, скорость, CPU, RAM, свободное место, диск/сеть, текущие загрузки, ошибки.
Перегруженному серверу или серверу, у которого заканчивается место, новые блоки не выдаются.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class WorkerSnapshot:
    active_chunks: int = 0
    free_threads: int | None = None
    avg_rate: float = 0.0
    cpu: float | None = None
    ram_pct: float | None = None
    free_disk_gb: float | None = None
    min_free_gb: float = 0.0
    active_downloads: int = 0
    window_requests: int = 0
    window_errors: int = 0
    disk_io_bps: float | None = None
    net_bps: float | None = None
    queued_downloads: int = 0           # длина очереди загрузок на агенте (отдельная от очереди проверок)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = "ok"


@dataclass(frozen=True)
class Policy:
    max_active_chunks: int = 2          # текущий + один «про запас», без накопления работы
    cpu_limit: float = 90.0
    ram_limit: float = 90.0
    error_ratio: float = 0.5
    min_requests_for_errors: int = 20
    max_active_downloads: int | None = None
    max_queued_downloads: int | None = None    # backpressure: очередь загрузок не должна расти бесконечно
    disk_io_limit_bps: float | None = None
    net_limit_bps: float | None = None


def can_lease(s: WorkerSnapshot, p: Policy = Policy()) -> Decision:
    if s.free_disk_gb is not None and s.free_disk_gb < s.min_free_gb:
        return Decision(False, "low_disk")
    if s.free_disk_gb is None and s.min_free_gb > 0:
        return Decision(False, "disk_unknown")      # резерв задан, но свободное место неизвестно: безопаснее не выдавать
    if (s.cpu is not None and s.cpu > p.cpu_limit) or (s.ram_pct is not None and s.ram_pct > p.ram_limit):
        return Decision(False, "overloaded")
    if s.window_requests >= p.min_requests_for_errors and s.window_errors / s.window_requests > p.error_ratio:
        return Decision(False, "error_storm")
    if p.max_active_downloads is not None and s.active_downloads >= p.max_active_downloads:
        return Decision(False, "download_backlog")
    if p.max_queued_downloads is not None and s.queued_downloads >= p.max_queued_downloads:
        return Decision(False, "download_backlog")
    if p.disk_io_limit_bps is not None and s.disk_io_bps is not None and s.disk_io_bps > p.disk_io_limit_bps:
        return Decision(False, "disk_io")
    if p.net_limit_bps is not None and s.net_bps is not None and s.net_bps > p.net_limit_bps:
        return Decision(False, "network")
    if s.active_chunks >= p.max_active_chunks or (s.free_threads is not None and s.free_threads <= 0
                                                  and s.active_chunks >= 1):
        return Decision(False, "no_threads")
    return Decision(True)
