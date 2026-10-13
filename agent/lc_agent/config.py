"""Конфигурация агента: аргументы командной строки и переменные окружения (секреты — только из файлов/окружения)."""
from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

AGENT_VERSION = "1.0.0"


@dataclass
class AgentConfig:
    coordinator_url: str
    name: str
    state_dir: Path
    storage_path: Path | None = None
    enroll_token: str | None = None
    verify_tls: bool | str = True        # True | False | путь к CA-сертификату
    log_level: str = "INFO"
    poll_idle_s: float = 2.0
    flush_interval_s: float = 2.0
    batch_size: int = 50
    agent_version: str = AGENT_VERSION
    heartbeat_override: float | None = None   # только для тестов/стенда
    reconcile_delay_s: float = 20.0           # первая сверка файлов с координатором после старта
    reconcile_interval_s: float = 90.0        # затем периодически
    stale_part_s: float = 900.0               # недокачанный файл без владельца удаляется через 15 мин (блок ушёл другому серверу)

    @classmethod
    def from_args(cls, argv: list[str] | None = None) -> "AgentConfig":
        p = argparse.ArgumentParser(prog="lc-agent", description="Агент рабочего сервера")
        p.add_argument("--coordinator", default=os.environ.get("LC_COORDINATOR_URL"), required=False)
        p.add_argument("--name", default=os.environ.get("LC_AGENT_NAME"))
        p.add_argument("--state-dir", default=os.environ.get("LC_STATE_DIR", "~/.lc_agent"))
        p.add_argument("--storage", default=os.environ.get("LC_STORAGE_PATH"))
        p.add_argument("--enroll-token-file", default=os.environ.get("LC_ENROLL_TOKEN_FILE"))
        p.add_argument("--ca-file", default=os.environ.get("LC_CA_FILE"))
        p.add_argument("--insecure", action="store_true", help="не проверять TLS (только для стенда)")
        p.add_argument("--log-level", default=os.environ.get("LC_LOG_LEVEL", "INFO"))
        a = p.parse_args(argv)
        if not a.coordinator or not a.name:
            p.error("--coordinator и --name обязательны")
        token = os.environ.get("LC_ENROLL_TOKEN")
        if a.enroll_token_file and Path(a.enroll_token_file).exists():
            token = Path(a.enroll_token_file).read_text(encoding="utf-8").strip()
        verify: bool | str = False if a.insecure else (a.ca_file or True)
        return cls(coordinator_url=a.coordinator.rstrip("/"), name=a.name,
                   state_dir=Path(a.state_dir).expanduser(),
                   storage_path=Path(a.storage).expanduser() if a.storage else None,
                   enroll_token=token, verify_tls=verify, log_level=a.log_level)
