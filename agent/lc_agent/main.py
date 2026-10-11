"""Точка входа агента: python -m lc_agent --coordinator https://host:8443 --name worker-01 ..."""
from __future__ import annotations

import asyncio
import signal
import sys

from lc_agent.client import CoordinatorClient
from lc_agent.config import AgentConfig
from lc_agent.runner import AgentRunner
from lc_common.logging import configure_logging


async def amain(cfg: AgentConfig) -> int:
    configure_logging("agent", cfg.log_level)
    client = CoordinatorClient(cfg.coordinator_url, verify=cfg.verify_tls)
    runner = AgentRunner(cfg, client)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, runner.request_stop)
        except NotImplementedError:   # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(runner.request_stop))
    await runner.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    cfg = AgentConfig.from_args(argv)
    return asyncio.run(amain(cfg))


if __name__ == "__main__":
    sys.exit(main())
