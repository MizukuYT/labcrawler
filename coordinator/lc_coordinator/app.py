"""Приложение координатора."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from sqlalchemy.exc import DBAPIError, OperationalError

from lc_coordinator.security import LoginLimiter, SessionManager, Settings
from lc_coordinator.services.loops import Background


def create_app(settings: Settings | None = None, background: bool = True, fast_s: float = 5.0,
               alerts_s: float = 10.0) -> FastAPI:
    settings = settings or Settings.from_env()
    bg = Background(fast_s=fast_s, alerts_s=alerts_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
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
    from lc_coordinator.secret_store import SecretProvider
    from lc_coordinator.ssh.gateway import AsyncsshConnector

    app.state.ssh_connector = AsyncsshConnector(SecretProvider(), settings.ssh_known_hosts, settings.ssh_insecure_hostkeys)

    @app.exception_handler(OperationalError)
    @app.exception_handler(DBAPIError)
    async def db_unavailable(request: Request, exc: Exception):
        # временная недоступность БД: агенты и UI повторят запрос, подтверждённые данные не теряются
        return JSONResponse({"detail": "база данных временно недоступна"}, status_code=503,
                            headers={"Retry-After": "5"})

    from lc_coordinator.api import audit, auth, jobs, workers, ws_ssh
    from lc_coordinator.web import views

    @app.exception_handler(views.LoginRedirect)
    async def to_login(request: Request, exc: Exception):
        return RedirectResponse("/login", status_code=303)

    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(workers.router)
    app.include_router(ws_ssh.router)
    app.include_router(audit.router)
    app.include_router(views.router)
    app.mount("/static", StaticFiles(directory=str(Path(views.__file__).parent / "static")), name="static")

    @app.get("/api/health")
    def health():
        return {"status": "ok", "db": "ok" if bg.db_ok else "degraded", "last_error": bg.last_error}

    return app
