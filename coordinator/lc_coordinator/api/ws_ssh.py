"""WebSocket-шлюз SSH (раздел 11.4): только администраторы, короткие сессии, аудит, автозавершение простоя."""
from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlparse

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from lc_common.logging import get_logger, mask_secrets
from lc_coordinator import models as m
from lc_coordinator.db import session_scope
from lc_coordinator.security import SESSION_COOKIE, Role, user_role
from lc_coordinator.services.audit import audit
from lc_coordinator.ssh.gateway import GatewayError, SshTarget, open_terminal
from lc_coordinator.ssh.policy import CommandPolicy

router = APIRouter()
log = get_logger(component="ssh-gateway")
_policy = CommandPolicy()

CLOSE_BAD_REQUEST, CLOSE_UNAUTH, CLOSE_FORBIDDEN = 4400, 4401, 4403


def _load(uid: int, worker_id: uuid.UUID):
    with session_scope() as s:
        u = s.get(m.User, uid)
        if not u or not u.is_active:
            return None
        role = user_role(s, u.id)
        w = s.get(m.Worker, worker_id)
        target = None
        if w:
            target = SshTarget(host=w.host, port=w.ssh_port, user=w.ssh_user or "", key_ref=w.ssh_key_ref if w.auth_method == "key" else None,
                               password_ref=w.ssh_key_ref if w.auth_method == "password_ref" else None, name=w.name)
        return u.id, u.username, role, target


def _audit(user_id: int | None, username: str, action: str, worker_id, ip: str | None, details: dict) -> None:
    with session_scope() as s:
        audit(s, user=SimpleNamespace(id=user_id, username=username), action=action, target_type="worker",
              target_id=worker_id, ip=ip, details=mask_secrets(details))


@router.websocket("/ws/ssh/{worker_id}")
async def ws_ssh(ws: WebSocket, worker_id: uuid.UUID):
    st = ws.app.state
    settings = st.settings
    ip = ws.client.host if ws.client else None
    # 1. защита от межсайтового подключения (CSWSH) и от открытого канала без TLS
    origin, host = ws.headers.get("origin"), ws.headers.get("host")
    if origin and urlparse(origin).netloc != host:
        await ws.close(code=CLOSE_FORBIDDEN)
        return
    secure = ws.url.scheme == "wss" or ws.headers.get("x-forwarded-proto") == "https"
    if settings.require_wss and not secure:
        await ws.close(code=CLOSE_BAD_REQUEST)
        return
    # 2. аутентификация и роль: только administrator
    sess = st.sessions.read(ws.cookies.get(SESSION_COOKIE))
    if not sess:
        await ws.close(code=CLOSE_UNAUTH)
        return
    info = await asyncio.to_thread(_load, sess["uid"], worker_id)
    if info is None:
        await ws.close(code=CLOSE_UNAUTH)
        return
    uid, username, role, target = info
    if role is None or role < Role.administrator:
        await asyncio.to_thread(_audit, uid, username, "ssh.denied_role", worker_id, ip, {"role": getattr(role, "name", None)})
        await ws.close(code=CLOSE_FORBIDDEN)
        return
    await ws.accept()
    sid = uuid.uuid4().hex[:12]

    async def send(obj: dict) -> None:
        await ws.send_json(obj)

    try:
        first = await asyncio.wait_for(ws.receive_json(), timeout=10)
        if first.get("type") != "auth" or not hmac.compare_digest(str(first.get("csrf", "")), sess["csrf"]):
            await send({"type": "error", "message": "неверный CSRF-токен"})
            await ws.close(code=CLOSE_UNAUTH)
            return
    except (asyncio.TimeoutError, ValueError, WebSocketDisconnect, KeyError):
        await ws.close(code=CLOSE_UNAUTH)
        return
    if target is None:
        await send({"type": "error", "message": "сервер не найден"})
        await ws.close(code=CLOSE_BAD_REQUEST)
        return

    async def on_command(kind: str, line: str, decision) -> None:
        action = "ssh.command" if kind == "command" else "ssh.command_denied"
        await asyncio.to_thread(_audit, uid, username, action, worker_id, ip,
                                {"session": sid, "command": line[:500], "rule": decision.rule})

    try:
        term = await open_terminal(st.ssh_connector, target, _policy, max_session_s=settings.ssh_max_session_s,
                                   idle_s=settings.ssh_idle_s, on_command=on_command)
    except GatewayError as e:
        await asyncio.to_thread(_audit, uid, username, "ssh.open_failed", worker_id, ip, {"session": sid, "error": str(e)})
        await send({"type": "error", "message": str(e)})
        await ws.close(code=CLOSE_BAD_REQUEST)
        return
    await asyncio.to_thread(_audit, uid, username, "ssh.open", worker_id, ip,
                            {"session": sid, "server": target.name, "max_session_s": settings.ssh_max_session_s,
                             "idle_s": settings.ssh_idle_s})
    await send({"type": "ready", "session": sid, "server": target.name, "idle_s": settings.ssh_idle_s,
                "max_session_s": settings.ssh_max_session_s})
    t0 = time.monotonic()
    reason = "client_closed"

    async def pump_out() -> str:
        while True:
            data = await term.read()
            if not data:
                return "remote_closed"
            await send({"type": "output", "data": data})

    async def watch() -> str:
        while True:
            await asyncio.sleep(0.5 if settings.ssh_idle_s < 5 else 5)
            r = term.expired()
            if r:
                return r

    async def pump_in() -> str:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == "input":
                for ev in await term.feed(str(msg.get("data", ""))[:4096]):
                    await send(ev)
            elif kind == "resize":
                term.resize(int(msg.get("cols", 100)), int(msg.get("rows", 30)))
            elif kind == "close":
                return "client_closed"

    tasks = {asyncio.create_task(pump_out()): "out", asyncio.create_task(watch()): "watch",
             asyncio.create_task(pump_in()): "in"}
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for d in done:
            try:
                reason = d.result()
            except (WebSocketDisconnect, ValueError):
                reason = "client_disconnected"
            except Exception as e:  # noqa: BLE001
                reason = f"error:{type(e).__name__}"
        for p in pending:
            p.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        try:
            await send({"type": "closed", "reason": reason})
        except Exception:  # noqa: BLE001
            pass
    finally:
        await term.close(reason)
        await asyncio.to_thread(_audit, uid, username, "ssh.close", worker_id, ip,
                                {"session": sid, "reason": reason, "duration_s": round(time.monotonic() - t0, 1)})
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
