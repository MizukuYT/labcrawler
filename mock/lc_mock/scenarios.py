"""Состояние и правила mock-сервиса."""
from __future__ import annotations

import hashlib
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def b62(n: int, width: int) -> str:
    s = ""
    while n:
        n, r = divmod(n, 62)
        s = B62[r] + s
    return s.rjust(width, "0")


def shortcode(i: int) -> str:
    tail = hashlib.sha256(f"sc:{i}".encode()).digest()
    return b62(i, 11) + b62(int.from_bytes(tail[:8], "big"), 11)[:11]


def id_from_shortcode(code: str) -> int | None:
    if len(code) != 22 or any(c not in B62 for c in code):
        return None
    n = 0
    for c in code[:11]:
        n = n * 62 + B62.index(c)
    return n if shortcode(n) == code else None


@dataclass
class Rule:
    match: dict[str, Any]
    action: str
    params: dict[str, Any] = field(default_factory=dict)

    def matches(self, i: int) -> bool:
        m = self.match
        if m.get("all"):
            return True
        if "ids" in m:
            a, b = m["ids"]
            return a <= i <= b
        if "mod" in m:
            mod, r = m["mod"]
            return i % mod == r
        return False


@dataclass
class Config:
    range_enabled: bool = True
    file_size: int = 1_048_576
    file_sizes: dict[int, int] = field(default_factory=dict)
    drop_after: int | None = None          # оборвать загрузку после N байт (одноразово на запрос)
    drop_once: bool = True
    slow_bps: int | None = None            # ограничить скорость отдачи файла
    latency_ms: int = 0
    rate_rps: float | None = None          # включает 429 при превышении
    rate_retry_after: int = 1
    etag_salt: str = ""
    hls_mode: str = "open"                # open|separate|encrypted|live|forbidden|missing|asset_forbidden
    hls_segments: int = 12
    hls_segment_bytes: int = 20000
    hls_init_bytes: int = 800
    content_groups: int = 0               # >0: разные ID отдают одинаковое содержимое (группы по (id//10) % N)


class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.rules: list[Rule] = []
        self.cfg = Config()
        self.by_status: Counter[int] = Counter()
        self.by_path: Counter[str] = Counter()
        self.total = 0
        self.timeline: dict[int, Counter[str]] = defaultdict(Counter)
        self.window: deque[float] = deque()
        self.dropped_ids: set[int] = set()
        self.inflight = 0
        self.max_inflight = 0
        self.vids: dict[str, int] = {}

    def record(self, status: int, path_kind: str) -> None:
        self.total += 1
        self.by_status[status] += 1
        self.by_path[path_kind] += 1
        t = int(time.time())
        self.timeline[t]["requests"] += 1
        self.timeline[t][str(status)] += 1
        for old in [k for k in self.timeline if k < t - 900]:
            del self.timeline[old]

    def over_limit(self) -> bool:
        if not self.cfg.rate_rps:
            return False
        now = time.monotonic()
        self.window.append(now)
        while self.window and now - self.window[0] > 1.0:
            self.window.popleft()
        return len(self.window) > self.cfg.rate_rps

    def rule_for(self, i: int) -> Rule | None:
        for r in self.rules:
            if r.matches(i):
                return r
        return None

    def size_of(self, i: int) -> int:
        return self.cfg.file_sizes.get(i, self.cfg.file_size)


def default_behavior(i: int) -> tuple[str, dict[str, Any]]:
    """Детерминированное поведение без правил."""
    if i % 10 == 0:
        return "found", {"allowed": True}
    if i % 10 == 5:
        return "found", {"allowed": False}
    if i % 17 == 0:
        return "403", {}
    return "404", {}
