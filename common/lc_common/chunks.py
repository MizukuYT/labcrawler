"""Разбиение диапазона на небольшие блоки (раздел 6.1).

Блок — пара [start, end] включительно. Блоки не пересекаются и не оставляют пропусков.
"""
from __future__ import annotations

from collections.abc import Iterator

from lc_common.ranges import MAX_ID, IdRange


def next_chunk(r: IdRange, size: int, after: int | None) -> tuple[int, int] | None:
    """Следующий блок после `after` (последний выданный range_end, None — первый блок).

    Возвращает None, если конечный диапазон исчерпан.
    """
    if size <= 0:
        raise ValueError("размер блока должен быть > 0")
    start = r.start if after is None else after + 1
    if start > MAX_ID or (r.end is not None and start > r.end):
        return None
    end = start + size - 1
    limit = MAX_ID if r.end is None else r.end
    return start, min(end, limit)


def iter_chunks(r: IdRange, size: int) -> Iterator[tuple[int, int]]:
    """Все блоки конечного диапазона."""
    if r.end is None:
        raise ValueError("iter_chunks работает только с конечным диапазоном")
    after: int | None = None
    while (c := next_chunk(r, size, after)) is not None:
        yield c
        after = c[1]
