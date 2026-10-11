"""Детерминированное содержимое тестовых файлов (без хранения на диске)."""
from __future__ import annotations

import hashlib
from collections.abc import Iterator

BLOCK = 32 * 1024


def _block(file_id: int, n: int) -> bytes:
    seed = hashlib.sha256(f"mock-file:{file_id}:{n}".encode()).digest()
    return seed * (BLOCK // len(seed))


def read_range(file_id: int, start: int, end: int, step: int = 64 * 1024) -> Iterator[bytes]:
    """Байты [start, end] включительно."""
    pos = start
    while pos <= end:
        n = pos // BLOCK
        blk = _block(file_id, n)
        off = pos - n * BLOCK
        take = min(BLOCK - off, end - pos + 1, step)
        yield blk[off:off + take]
        pos += take


def sha256_of(file_id: int, size: int) -> str:
    h = hashlib.sha256()
    for part in read_range(file_id, 0, size - 1):
        h.update(part)
    return h.hexdigest()
