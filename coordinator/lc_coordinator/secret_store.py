"""Менеджер секретов: значения читаются из файлов/окружения и не попадают в логи и API (раздел 14).

Ссылки: "file:/run/secrets/x", "env:NAME", либо просто путь к файлу.
"""
from __future__ import annotations

import os
from pathlib import Path


class SecretError(RuntimeError):
    pass


class Secret:
    """Обёртка: repr/str скрывают значение; получить его можно только явно через .reveal()."""

    __slots__ = ("_v", "ref")

    def __init__(self, value: str, ref: str = ""):
        self._v = value
        self.ref = ref

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return f"Secret(ref={self.ref!r}, value=***)"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return "***"


class SecretProvider:
    def __init__(self, base_dir: str | None = None):
        self.base_dir = base_dir

    def get(self, ref: str) -> Secret:
        if ref.startswith("env:"):
            name = ref[4:]
            if name not in os.environ:
                raise SecretError(f"переменная окружения {name} не задана")
            return Secret(os.environ[name], ref)
        path = ref[5:] if ref.startswith("file:") else ref
        p = Path(path)
        if not p.is_absolute() and self.base_dir:
            p = Path(self.base_dir) / p
        try:
            return Secret(p.read_text(encoding="utf-8").rstrip("\r\n"), ref)
        except OSError as e:
            raise SecretError(f"секрет {ref!r} недоступен ({e.__class__.__name__})") from None
