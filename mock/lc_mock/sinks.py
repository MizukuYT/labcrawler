"""Приёмники уведомлений для mock-сервиса (раздел 24): webhook, Telegram Bot API и SMTP-ловушка.

* POST /_sink/webhook            — принимает JSON, запоминает вместе с заголовками (в т.ч. X-LC-Signature);
* POST /bot{token}/sendMessage   — как Telegram Bot API (ответ {"ok": true});
* SMTP на порту LC_MOCK_SMTP_PORT (если задан) — письма доступны в GET /_sink/mail;
* GET /_sink/{webhook|telegram|mail}, DELETE /_sink — просмотр и очистка; POST /_sink/mode {"fail": N} — первые N
  доставок завершаются ошибкой 500 (проверка повторных попыток).
"""
from __future__ import annotations

import os
from email import message_from_bytes
from email.policy import default as default_policy
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()
sink: dict[str, Any] = {"webhook": [], "telegram": [], "mail": [], "fail": 0}
_smtp = None


@router.post("/_sink/webhook")
async def webhook(request: Request):
    if sink["fail"] > 0:
        sink["fail"] -= 1
        return JSONResponse({"error": "mock: временная ошибка"}, status_code=500)
    body = await request.body()
    try:
        data = await request.json()
    except ValueError:
        data = None
    sink["webhook"].append({"json": data, "raw": body.decode("utf-8", "replace"), "headers": dict(request.headers)})
    return {"ok": True}


@router.post("/bot{token}/sendMessage")
async def telegram(token: str, request: Request):
    if sink["fail"] > 0:
        sink["fail"] -= 1
        return JSONResponse({"ok": False}, status_code=500)
    data = await request.json()
    sink["telegram"].append({"token": token, "chat_id": data.get("chat_id"), "text": data.get("text")})
    return {"ok": True, "result": {"message_id": len(sink["telegram"])}}


@router.post("/_sink/mode")
async def mode(request: Request):
    sink["fail"] = int((await request.json()).get("fail", 0))
    return {"ok": True}


@router.get("/_sink/{kind}")
def show(kind: str):
    return sink.get(kind, []) if kind in ("webhook", "telegram", "mail") else JSONResponse({"error": "?"}, status_code=404)


@router.delete("/_sink")
def clear():
    for k in ("webhook", "telegram", "mail"):
        sink[k].clear()
    sink["fail"] = 0
    return {"ok": True}


class _Handler:
    async def handle_DATA(self, server, session, envelope):      # noqa: N802 — имя задаёт aiosmtpd
        msg = message_from_bytes(envelope.content, policy=default_policy)
        body = msg.get_body(preferencelist=("plain",))
        sink["mail"].append({"from": envelope.mail_from, "to": list(envelope.rcpt_tos), "subject": msg["Subject"],
                             "body": body.get_content() if body else ""})
        return "250 OK"


def start_smtp() -> None:
    """SMTP-ловушка (без аутентификации и TLS) — только если задан LC_MOCK_SMTP_PORT."""
    global _smtp
    port = os.environ.get("LC_MOCK_SMTP_PORT")
    if not port or _smtp is not None:
        return
    from aiosmtpd.controller import Controller

    _smtp = Controller(_Handler(), hostname="0.0.0.0", port=int(port))
    _smtp.start()
