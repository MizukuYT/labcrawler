"""Нагрузочные тесты: координатор и mock — отдельными процессами (иначе все делят GIL с агентами)."""
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from lc_agent.client import CoordinatorClient
from lc_agent.config import AgentConfig
from lc_agent.runner import AgentRunner
from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.services import jobs as jobsvc
from tests.conftest import _free_port
from tests.integration.conftest import wait_for  # noqa: F401


def _wait_http(url: str, timeout: float = 40.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if httpx.get(url, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"сервис не поднялся: {url}")


class LoadEnv:
    def __init__(self, engine, pg_url, tmp):
        self.engine, self.tmp = engine, tmp
        self.mock_port, self.coord_port = _free_port(), _free_port()
        self.mock = f"http://127.0.0.1:{self.mock_port}"
        self.coord = f"http://127.0.0.1:{self.coord_port}"
        env = {**os.environ, "DATABASE_URL": pg_url, "LC_SESSION_SECRET": "load-test-secret", "LC_INSECURE_COOKIES": "1",
               "LC_BALANCER_RAM_LIMIT": "100", "LC_PORT": str(self.coord_port), "LC_BIND": "127.0.0.1", "LC_LOG_LEVEL": "ERROR"}
        self.procs = [
            subprocess.Popen([sys.executable, "-m", "uvicorn", "lc_mock.server:app", "--host", "127.0.0.1", "--port",
                              str(self.mock_port), "--log-level", "error", "--no-access-log"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
            # LC_LOAD_COORD_LOG=файл — сохранить журнал координатора (для разбора ответов 500)
            subprocess.Popen([sys.executable, "-m", "lc_coordinator.serve"], env=env, **(
                {"stdout": (lf := open(os.environ["LC_LOAD_COORD_LOG"], "ab")), "stderr": subprocess.STDOUT}
                if os.environ.get("LC_LOAD_COORD_LOG")
                else {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL})),
        ]
        _wait_http(f"{self.mock}/_admin/health")
        _wait_http(f"{self.coord}/api/health")
        self.runners: list[AgentRunner] = []
        self.job_id = 0
        self.tokens: dict[str, str] = {}

    def make_job(self, yaml: str) -> int:
        with Session(self.engine) as s:
            job, tokens = jobsvc.create_job(s, JobConfig.load_yaml(yaml), user=None, name="load")
            s.commit()
            self.job_id, self.tokens = job.id, tokens
        return self.job_id

    def start_job(self) -> None:
        with Session(self.engine) as s:
            jobsvc.start(s, self.job_id)
            s.commit()

    def state(self) -> str:
        with Session(self.engine) as s:
            return s.get(m.Job, self.job_id).state

    def statuses(self) -> Counter:
        with Session(self.engine) as s:
            return Counter(dict(s.query(m.Item.status, m.func.count()).filter_by(job_id=self.job_id).group_by(m.Item.status)))

    def mock_stats(self) -> dict:
        return httpx.get(f"{self.mock}/_admin/stats", timeout=10).json()

    def mock_post(self, path: str, body: dict) -> None:
        httpx.post(f"{self.mock}{path}", json=body, timeout=10)

    async def spawn(self, name: str, hb: float = 2.0) -> AgentRunner:
        st = self.tmp / name
        cfg = AgentConfig(coordinator_url=self.coord, name=name, state_dir=st / "state", storage_path=(st / "storage").resolve(),
                          enroll_token=self.tokens.get(name), heartbeat_override=hb, poll_idle_s=0.2, flush_interval_s=1.0)
        r = AgentRunner(cfg, CoordinatorClient(self.coord, max_wait=20))
        await r.start()
        self.runners.append(r)
        return r

    async def stop(self):
        for r in self.runners:
            try:
                await r.shutdown(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        for p in self.procs:
            p.kill()
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture()
async def load(engine, pg_url, tmp_path):
    env = LoadEnv(engine, pg_url, tmp_path)
    yield env
    await env.stop()


def servers_yaml(tmp: Path, n: int, threads: int, storage: bool = True) -> str:
    return "".join(
        f"  - {{name: a{i:02d}, host: 127.0.0.1, ssh_user: u, ssh_key: /k, threads: {threads}, min_free_space_gb: 1, "
        f"storage_path: '{(tmp / f'a{i:02d}' / 'storage').resolve()}'}}\n" for i in range(n))


def job_yaml(mock: str, tmp: Path, *, to: int, chunk: int, agents: int, threads: int, rps: float = 100000, extra: str = "",
             req_timeout: int = 30) -> str:
    return (f"job:\n  range: {{from: 0, to: {to}}}\n  chunk_size: {chunk}\n  lease_seconds: 30\n  global_rate_limit_rps: {rps}\n"
            f"  url_template: \"{mock}/{{id}}\"\n  allowed_hosts: [127.0.0.1]\n  request_timeout_seconds: {req_timeout}\n"
            f"  retry_base_delay_seconds: 0.1\n  retry_max_delay_seconds: 1\n{extra}servers:\n{servers_yaml(tmp, agents, threads)}")
