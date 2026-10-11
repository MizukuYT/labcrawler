"""Структурное логирование с маскированием секретов (раздел 15).

Обязательные поля записи: время (UTC), уровень, компонент, job_id, worker_id, chunk_id,
item_id, операция, результат, код ошибки, сообщение.
"""
from __future__ import annotations

import json
import logging as _logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, TextIO

MASK = "***"
REQUIRED_FIELDS = ("job_id", "worker_id", "chunk_id", "item_id", "op", "result", "error_code")

_SECRET_KEYS = (
    "password", "passwd", "token", "secret", "authorization", "cookie", "ssh_key",
    "private_key", "dsn", "api_key", "apikey", "passphrase", "csrf",
)

_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]+")
_URL_PASS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<user>[^:/@\s]+):(?P<pw>[^@\s]+)@")
_COOKIE_HDR = re.compile(r"(?i)\b(set-cookie|cookie)\s*:\s*[^\r\n]*")
_KV = re.compile(
    r"(?i)\b(password|passwd|token|secret|api[_-]?key|passphrase)\b(\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)


def _is_secret_key(key: Any) -> bool:
    k = str(key).lower()
    return any(s in k for s in _SECRET_KEYS)


def _mask_str(s: str) -> str:
    s = _PEM.sub(MASK, s)
    s = _COOKIE_HDR.sub(lambda m: f"{m.group(1)}: {MASK}", s)
    s = _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", s)
    s = _URL_PASS.sub(lambda m: f"{m.group('scheme')}{m.group('user')}:{MASK}@", s)
    s = _KV.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", s)
    return s


def mask_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: (MASK if _is_secret_key(k) else mask_secrets(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [mask_secrets(v) for v in obj]
    if isinstance(obj, str):
        return _mask_str(obj)
    return obj


class JsonFormatter(_logging.Formatter):
    def __init__(self, component: str):
        super().__init__()
        self.component = component

    def format(self, record: _logging.LogRecord) -> str:
        ctx = getattr(record, "ctx", {}) or {}
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "component": self.component,
        }
        for f in REQUIRED_FIELDS:
            out[f] = ctx.get(f)
        for k, v in ctx.items():
            if k not in out:
                out[k] = v
        out["message"] = record.getMessage()
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(mask_secrets(out), ensure_ascii=False, default=str)


def configure_logging(component: str, level: str = "INFO", stream: TextIO | None = None) -> None:
    root = _logging.getLogger("lc")
    root.handlers.clear()
    h = _logging.StreamHandler(stream or sys.stderr)
    h.setFormatter(JsonFormatter(component))
    root.addHandler(h)
    root.setLevel(level.upper())
    root.propagate = False


class StructLogger:
    def __init__(self, name: str = "lc", **ctx: Any):
        self._log = _logging.getLogger(name)
        self._ctx = ctx

    def bind(self, **ctx: Any) -> "StructLogger":
        return StructLogger(self._log.name, **{**self._ctx, **ctx})

    def _emit(self, level: int, msg: str, **fields: Any) -> None:
        self._log.log(level, msg, extra={"ctx": {**self._ctx, **fields}}, exc_info=fields.pop("exc_info", None))

    def debug(self, msg: str, **f: Any) -> None:
        self._emit(_logging.DEBUG, msg, **f)

    def info(self, msg: str, **f: Any) -> None:
        self._emit(_logging.INFO, msg, **f)

    def warning(self, msg: str, **f: Any) -> None:
        self._emit(_logging.WARNING, msg, **f)

    def error(self, msg: str, **f: Any) -> None:
        self._emit(_logging.ERROR, msg, **f)


def get_logger(**ctx: Any) -> StructLogger:
    return StructLogger("lc", **ctx)
