"""Приложение координатора."""
from __future__ import annotations

from fastapi import FastAPI

from lc_coordinator.security import LoginLimiter, SessionManager, Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(title="LabCrawler Coordinator", version="1.0.0", docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.settings = settings
    app.state.sessions = SessionManager(settings)
    app.state.login_limiter = LoginLimiter(settings.login_max_attempts, settings.login_window_s)

    from lc_coordinator.api import auth, jobs, workers

    app.include_router(auth.router)
    app.include_router(jobs.router)
    app.include_router(workers.router)

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    return app
