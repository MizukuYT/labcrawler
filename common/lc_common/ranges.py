"""Разбор диапазона идентификаторов (лабораторная, раздел 3).

Поддерживаемые варианты ввода:
  "[A,B]"  -> A..B включительно
  "A"      -> 0..A включительно
  "[A,]"   -> от A без верхней границы
  ""/None  -> от 0 без верхней границы
Эквивалент CLI: --from A --to B (range_from_cli).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_ID = 2**63 - 1  # BIGINT в PostgreSQL


class RangeError(ValueError):
    """Некорректный диапазон."""


@dataclass(frozen=True)
class IdRange:
    start: int
    end: int | None  # None = верхняя граница не задана

    @property
    def is_open(self) -> bool:
        return self.end is None

    def count(self) -> int | None:
        return None if self.end is None else self.end - self.start + 1


_NUM = r"([0-9]+)"  # только ASCII-цифры
_RE_SINGLE = re.compile(rf"^{_NUM}$")
_RE_PAIR = re.compile(rf"^\[\s*{_NUM}\s*,\s*{_NUM}?\s*\]$")


def _check_id(value: int, what: str) -> int:
    if value < 0:
        raise RangeError(f"{what} не может быть отрицательным: {value}")
    if value > MAX_ID:
        raise RangeError(f"{what} превышает максимум {MAX_ID}: {value}")
    return value


def _build(start: int, end: int | None) -> IdRange:
    _check_id(start, "Начало диапазона")
    if end is not None:
        _check_id(end, "Конец диапазона")
        if start > end:
            raise RangeError(f"Должно выполняться A <= B, получено {start} > {end}")
    return IdRange(start, end)


def parse_range(text: str | None) -> IdRange:
    if text is None or text.strip() == "":
        return IdRange(0, None)
    s = text.strip()
    m = _RE_SINGLE.match(s)
    if m:
        return _build(0, int(m.group(1)))
    m = _RE_PAIR.match(s)
    if m:
        a, b = m.group(1), m.group(2)
        return _build(int(a), int(b) if b is not None else None)
    raise RangeError(
        f"Не удалось разобрать диапазон {text!r}. Допустимо: [A,B], A, [A,] или пусто"
    )


def range_from_cli(from_: int | None, to: int | None) -> IdRange:
    """--from/--to: нет --from -> 0, нет --to -> верхняя граница открыта."""
    return _build(0 if from_ is None else from_, to)
