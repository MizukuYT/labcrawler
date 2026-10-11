import math

import pytest
from hypothesis import given, strategies as st

from lc_common.chunks import iter_chunks, next_chunk
from lc_common.ranges import IdRange


def test_finite_split():
    assert list(iter_chunks(IdRange(0, 9), 4)) == [(0, 3), (4, 7), (8, 9)]


def test_single_id():
    assert list(iter_chunks(IdRange(5, 5), 1000)) == [(5, 5)]


def test_open_range_progression():
    r = IdRange(100, None)
    first = next_chunk(r, 1000, None)
    assert first == (100, 1099)
    assert next_chunk(r, 1000, first[1]) == (1100, 2099)


def test_finite_exhausted_returns_none():
    assert next_chunk(IdRange(0, 9), 5, 9) is None
    assert next_chunk(IdRange(0, 9), 5, 4) == (5, 9)


def test_bad_size():
    with pytest.raises(ValueError):
        next_chunk(IdRange(0, 9), 0, None)
    with pytest.raises(ValueError):
        list(iter_chunks(IdRange(0, 9), -1))


def test_iter_chunks_rejects_open():
    with pytest.raises(ValueError):
        list(iter_chunks(IdRange(0, None), 10))


@given(st.integers(0, 10_000), st.integers(0, 10_000), st.integers(1, 500))
def test_no_gaps_no_overlap(a, b, size):
    start, end = min(a, b), max(a, b)
    chunks = list(iter_chunks(IdRange(start, end), size))
    assert chunks[0][0] == start and chunks[-1][1] == end
    for (s1, e1), (s2, e2) in zip(chunks, chunks[1:]):
        assert s2 == e1 + 1  # без пропусков и пересечений
    for s, e in chunks:
        assert s <= e and e - s + 1 <= size
    assert len(chunks) == math.ceil((end - start + 1) / size)
