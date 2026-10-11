"""HTTP-клиент агента к координатору: токен, версия API, повторы при временной недоступности."""
from __future__ import annotations

import asyncio
import random
from typing import Any

import httpx

from lc_common.retry import retry_delay
from lc_common.schemas import (
    API_VERSION, CompleteReq, FailReq, HeartbeatReq, HeartbeatResp, LeasedChunk, ProgressReq, RegisterReq, RegisterResp,
)


class CoordinatorError(Exception):
    pass


class StaleLeaseError(CoordinatorError):
    """409: блок передан другому агенту (аренда потеряна)."""


class AuthError(CoordinatorError):
    pass


class Unavailable(CoordinatorError):
    pass


class VersionError(CoordinatorError):
    pass


TRANSIENT = {429, 500, 502, 503, 504}


class CoordinatorClient:
    def __init__(self, base_url: str, *, verify: bool | str = True, token: str | None = None,
                 worker_id: str | None = None, http: httpx.AsyncClient | None = None, max_wait: float = 120.0,
                 sleep=asyncio.sleep):
        self.base_url, self.token, self.worker_id = base_url.rstrip("/"), token, worker_id
        self.max_wait, self.sleep = max_wait, sleep
        self.http = http or httpx.AsyncClient(verify=verify, timeout=30.0)
        self._rng = random.Random()

    def _headers(self) -> dict[str, str]:
        h = {"X-Agent-Api": API_VERSION}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    async def _call(self, method: str, path: str, body: Any = None, *, patient: bool = True) -> httpx.Response:
        """Повторяет при сетевых ошибках и 429/5xx (рестарт координатора/БД) до max_wait секунд."""
        waited, attempt = 0.0, 0
        while True:
            try:
                r = await self.http.request(method, self.base_url + path, json=body, headers=self._headers())
            except httpx.HTTPError as e:
                err: Exception = Unavailable(f"{e.__class__.__name__}")
            else:
                if r.status_code == 409:
                    raise StaleLeaseError(r.text)
                if r.status_code in (401, 403):
                    raise AuthError(f"{r.status_code}: {r.text[:200]}")
                if r.status_code == 426:
                    raise VersionError(r.text)
                if r.status_code not in TRANSIENT:
                    return r
                err = Unavailable(f"HTTP {r.status_code}")
            if not patient or waited >= self.max_wait:
                raise err
            d = retry_delay(attempt, 0.5, 5.0, self._rng)
            attempt += 1
            waited += d
            await self.sleep(d)

    async def register(self, req: RegisterReq) -> RegisterResp:
        r = await self._call("POST", "/api/workers/register", req.model_dump(mode="json"))
        r.raise_for_status()
        resp = RegisterResp.model_validate(r.json())
        self.token, self.worker_id = resp.token, resp.worker_id
        return resp

    def _p(self, tail: str) -> str:
        return f"/api/workers/{self.worker_id}/{tail}"

    async def heartbeat(self, req: HeartbeatReq) -> HeartbeatResp:
        r = await self._call("POST", self._p("heartbeat"), req.model_dump(mode="json"), patient=False)
        r.raise_for_status()
        return HeartbeatResp.model_validate(r.json())

    async def lease(self) -> tuple[LeasedChunk | None, str | None]:
        r = await self._call("POST", self._p("lease"), patient=False)
        if r.status_code == 204:
            return None, r.headers.get("X-Lease-Denied")
        r.raise_for_status()
        return LeasedChunk.model_validate(r.json()), None

    async def progress(self, req: ProgressReq) -> dict:
        r = await self._call("POST", self._p("progress"), req.model_dump(mode="json"))
        if r.status_code >= 400:
            raise CoordinatorError(f"progress rejected: {r.status_code} {r.text[:200]}")
        return r.json()

    async def complete(self, req: CompleteReq) -> dict:
        r = await self._call("POST", self._p("complete"), req.model_dump(mode="json"))
        r.raise_for_status()
        return r.json()

    async def fail(self, req: FailReq) -> dict:
        r = await self._call("POST", self._p("fail"), req.model_dump(mode="json"))
        r.raise_for_status()
        return r.json()

    async def aclose(self) -> None:
        await self.http.aclose()
