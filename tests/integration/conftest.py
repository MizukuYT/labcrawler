import pytest
from fastapi.testclient import TestClient

AGENT_HDR = {"X-Agent-Api": "1"}

ENV_YAML = """
job:
  range: {from: 0, to: 999}
  threads: 4
  chunk_size: 100
  global_rate_limit_rps: 20
  url_template: "http://mock.local/{id}"
servers:
  - {name: w1, host: 10.0.0.1, ssh_user: u, ssh_key: /k1, storage_path: /data/videos, threads: 2, min_free_space_gb: 5}
  - {name: w2, host: 10.0.0.2, ssh_user: u, ssh_key: /k2, storage_path: /data/videos, threads: 4}
  - {name: w3, host: 10.0.0.3, ssh_user: u, ssh_key: /k3, storage_path: /data/videos}
"""


class Agent:
    def __init__(self, app, name, worker_id, token):
        self.name, self.id, self.token = name, worker_id, token
        self.c = TestClient(app, base_url="https://testserver")
        self.h = {**AGENT_HDR, "Authorization": f"Bearer {token}"}

    def post(self, path, json=None):
        return self.c.post(f"/api/workers/{self.id}/{path}", json=json, headers=self.h)

    def heartbeat(self, **kw):
        body = {"agent_version": "1.0.0", "resources": {}, "metrics": {}, **kw}
        return self.post("heartbeat", body)

    def lease(self):
        return self.post("lease")


def register_all(app, clients, job):
    out = {}
    for name, tok in job["enrollment_tokens"].items():
        c = TestClient(app, base_url="https://testserver")
        r = c.post("/api/workers/register", headers=AGENT_HDR, json={
            "name": name, "enrollment_token": tok, "agent_version": "1.0.0", "resources": {}})
        assert r.status_code == 200, r.text
        out[name] = Agent(app, name, r.json()["worker_id"], r.json()["token"])
    return out


@pytest.fixture()
def env(lc_app, clients):
    co, ho = clients["operator"]
    job = co.post("/api/jobs", json={"name": "t", "config_yaml": ENV_YAML}, headers=ho).json()
    co.post(f"/api/jobs/{job['id']}/start", headers=ho)
    agents = register_all(lc_app, clients, job)

    class Env:
        pass

    e = Env()
    e.app, e.clients, e.job_id, e.agents = lc_app, clients, job["id"], agents
    e.op = lambda name: co.post(f"/api/jobs/{e.job_id}/{name}", headers=ho)
    return e


# --------------------------------------------------------------------- живой координатор и флот агентов

import asyncio
import threading
import time as _t
from pathlib import Path

from tests.conftest import _free_port


class LiveCoord(str):
    """URL живого координатора (str) + управление процессом: остановка и повторный запуск на том же порту."""

    def __new__(cls, port: int, settings_kw: dict | None = None, app_kw: dict | None = None, bind: str = "127.0.0.1"):
        obj = super().__new__(cls, f"http://127.0.0.1:{port}")
        obj.port, obj.server, obj.thread, obj.bind = port, None, None, bind
        obj.settings_kw, obj.app_kw = dict(settings_kw or {}), dict(app_kw or {})
        return obj

    def start(self, fast_s: float = 0.5, alerts_s: float = 1.0):
        import uvicorn

        from lc_coordinator.app import create_app
        from lc_coordinator.security import Settings

        kw = {"session_secret": "test-secret", "secure_cookies": True, "balancer_ram_limit": 100.0, **self.settings_kw}
        app = create_app(Settings(**kw), fast_s=fast_s, alerts_s=alerts_s, **self.app_kw)
        self.app = app
        self.server = uvicorn.Server(uvicorn.Config(app, host=self.bind, port=self.port, log_level="error",
                                                    lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return
            _t.sleep(0.05)
        raise RuntimeError("координатор не запустился")

    def stop(self):
        if self.server:
            self.server.should_exit = True
            self.thread.join(timeout=10)
            self.server = None


@pytest.fixture()
def live_coord(lc_app):
    """Реальный uvicorn с координатором (для агентов по HTTP); можно останавливать и перезапускать."""
    lc = LiveCoord(_free_port())
    lc.start()
    yield lc
    lc.stop()


@pytest.fixture()
def live_coord_signed(lc_app):
    """Координатор в режиме обязательной подписи служебных сообщений (signing_mode=required)."""
    lc = LiveCoord(_free_port(), settings_kw={"signing_mode": "required"})
    lc.start()
    yield lc
    lc.stop()


async def wait_for(fn, timeout=60.0, step=0.2, what="условие"):
    end = _t.monotonic() + timeout
    while _t.monotonic() < end:
        v = fn()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError(f"не дождались: {what}")


def crash(runner):
    """Имитация kill -9: все задачи агента обрываются без освобождения блоков."""
    runner.stopping = True
    for t in runner._tasks:
        t.cancel()
    for c in runner.ctxs:
        for t in [c.fin_task, *c.dl_tasks]:
            if t:
                t.cancel()
