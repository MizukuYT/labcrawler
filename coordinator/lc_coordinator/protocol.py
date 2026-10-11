"""Служебный протокол агентов: подпись ответов координатора и серверные спаны трассировки (раздел 24).

Обработчики маршрутов `/api/workers/…` и `/api/agent/…` кладут в `request.state` контекст:
  sign_key / sign_nonce — ключ сервера и nonce проверенного запроса (ставит зависимость `current_worker`);
  trace_id / span_id    — трейс блока (его создаёт lease); иначе берётся из заголовка `traceparent` агента;
  span_ctx              — job_id/chunk_id/атрибуты для спана.
"""
from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from lc_common import signing
from lc_common.tracing import format_traceparent, new_span_id, parse_traceparent, utc_iso

PREFIXES = ("/api/workers/", "/api/agent/")


class AgentProtocolMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith(PREFIXES):
            return await call_next(request)
        inbound = parse_traceparent(request.headers.get("traceparent"))
        start, t0 = time.time(), time.perf_counter()
        response = await call_next(request)
        body = b"".join([chunk async for chunk in response.body_iterator])
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}

        st = request.state
        key, nonce = getattr(st, "sign_key", None), getattr(st, "sign_nonce", None)
        if key is not None and nonce:
            headers.update(signing.sign_response(key, response.status_code, nonce, body))

        trace_id = getattr(st, "trace_id", None) or (inbound[0] if inbound else None)
        if trace_id:
            span_id = getattr(st, "span_id", None) or new_span_id()
            headers["traceparent"] = format_traceparent(trace_id, span_id)
            store = getattr(request.app.state, "traces", None)
            if store is not None:
                route = request.scope.get("route")
                ctx = getattr(st, "span_ctx", None) or {}
                store.add({
                    "trace_id": trace_id, "span_id": span_id,
                    "parent_id": (inbound[1] if inbound else None) if not getattr(st, "span_is_root", False) else None,
                    "name": f"{request.method} {getattr(route, 'path', request.url.path)}", "service": "coordinator",
                    "start": utc_iso(start), "duration_ms": round((time.perf_counter() - t0) * 1000, 3),
                    "status": "error" if response.status_code >= 500 else "ok",
                    "attrs": {"http.status": response.status_code, "node": getattr(request.app.state, "node_id", ""),
                              **(ctx.get("attrs") or {})},
                }, worker_id=getattr(st, "worker_id", None), job_id=ctx.get("job_id"), chunk_id=ctx.get("chunk_id"))
        return Response(content=body, status_code=response.status_code, headers=headers)
