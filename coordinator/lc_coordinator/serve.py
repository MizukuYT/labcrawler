"""Запуск координатора: python -m lc_coordinator.serve (за TLS-прокси) — настройки из окружения."""
from __future__ import annotations

import os

import uvicorn

from lc_common.logging import configure_logging
from lc_coordinator import db
from lc_coordinator.app import create_app


def build():
    configure_logging("coordinator", os.environ.get("LC_LOG_LEVEL", "INFO"))
    db.init_db()
    return create_app()


if __name__ == "__main__":
    uvicorn.run(build(), host=os.environ.get("LC_BIND", "0.0.0.0"), port=int(os.environ.get("LC_PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips=os.environ.get("LC_FORWARDED_IPS", "*"), log_level="warning")
