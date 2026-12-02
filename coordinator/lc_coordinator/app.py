"""Приложение координатора."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from lc_common.signing import NonceCache
from lc_coordinator.protocol import AgentProtocolMiddleware
from lc_coordinator.secret_store import SecretProvider
from lc_coordinator.security import LoginLimiter, SessionManager, Settings
from lc_coordinator.services.ha import Cluster
from lc_coordinator.services.loops import Background
from lc_coordinator.services.tracing import TraceStore


def create_app(settings: Settings | None = None, background: bool = True, fast_s: float = 5.0,
               alerts_s: float = 10.0, control_s: float = 5.0, notify_s: float = 5.0, cluster_s: float = 3.0) -> FastAPI:
    settings = settings or Settings.from_env()
    node_id = settings.node_id or f"node-{os.getpid()}"
    traces = TraceStore(otlp_endpoint=settings.otlp_endpoint)
    secrets = SecretProvider()
    # выборы лидера нужны только при работе фоновых процессов; API без состояния работает на любом экземпляре
    cluster = Cluster(node_id, settings.node_url) if background else None
    bg = Background(fast_s=fast_s, alerts_s=alerts_s, control_s=control_s, notify_s=notify_s, cluster_s=cluster_s, cluster=cluster,
                    traces=traces, secrets=secrets, coordinator_url=settings.public_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # число одновременно выполняемых запросов не больше размера пула БД (за вычетом фоновых задач): иначе потоки
        # занимают соединения, ждут блокировок и исчерпывают пул (таймаут 30 с -> ошибки); лишние запросы ждут в очереди
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = int(os.environ.get("LC_REQUEST_THREADS", "32"))
        if background:
            await bg.start()
        yield
        if background:
            await bg.stop()

    app = FastAPI(title="LabCrawler Coordinator", version="1.0.0", docs_url="/api/docs",
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.state.settings = settings
    app.state.sessions = SessionManager(settings)
    app.state.login_limiter = LoginLimiter(settings.login_max_attempts, settings.login_window_s)
    app.state.background = bg
    app.state.nonces = NonceCache()
    app.state.traces = traces
    app.state.cluster = cluster
    app.state.node_id = node_id
    app.state.secrets = secrets
    app.add_middleware(AgentProtocolMiddleware)
    from lc_coordinator.web.formbridge import FormBridge

    app.add_middleware(FormBridge)           # обычные HTML-формы -> обработчики /ui/* (сайт без JavaScript)
    from lc_coordinator.ssh.gateway import AsyncsshConnector

    app.state.ssh_connector = AsyncsshConnector(SecretProvider(), settings.ssh_known_hosts, settings.ssh_insecure_hostkeys,
                                                known_hosts_extra=settings.ssh_known_hosts_extra)

    @app.exception_handler(OperationalError)
    @app.exception_handler(DBAPIError)
    @app.exception_handler(PoolTimeout)             # пул соединений занят дольше таймаута: перегрузка, а не ошибка сервера
    async def db_unavailable(request: Request, exc: Exception):
        # временная недоступность БД: агенты и UI повторят запрос, подтверждённые данные не теряются
        return JSONResponse({"detail": "база данных временно недоступна"}, status_code=503,
                            headers={"Retry-After": "5"})

    from lc_coordinator.api import audit, auth, jobs, ops, workers, ws_ssh
    from lc_coordinator.web import onboarding, views

    @app.exception_handler(views.LoginRedirect)
    async def to_login(request: Request, exc: Exception):
        return RedirectResponse("/login", status_code=303)

    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(workers.router)
    app.include_router(ws_ssh.router)
    app.include_router(audit.router)
    app.include_router(ops.router)
    app.include_router(views.router)
    app.include_router(onboarding.router)
    app.mount("/static", StaticFiles(directory=str(Path(views.__file__).parent / "static")), name="static")

    @app.get("/api/health")
    def health():
        return {"status": "ok", "db": "ok" if bg.db_ok else "degraded", "last_error": bg.last_error,
                "node": node_id, "leader": bool(cluster and cluster.is_leader)}

    return app
