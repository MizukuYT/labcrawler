"""Уведомления об инцидентах по электронной почте и в мессенджеры (раздел 24).

Каналы: `email` (SMTP: none/STARTTLS/SSL), `telegram` (Bot API), `webhook` (generic JSON, Slack-совместимый, Discord;
необязательная подпись HMAC-SHA256 в заголовке X-LC-Signature). Секреты (пароль SMTP, токен бота, ключ подписи) хранятся
только ссылками на файлы/окружение и в API не возвращаются.

Схема доставки — outbox:
1. `collect()` просматривает новые события журнала (курсор в app_settings) и для подходящих каналов создаёт строки
   `notifications` (уникальность канал+событие исключает дубли даже при смене лидера);
2. `deliver()` отправляет ожидающие с повторами и нарастающей задержкой (10 с, 30 с, 2 мин, 10 мин, 30 мин),
   затем помечает `failed`. Сбой канала не влияет на работу системы и фиксируется в журнале.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_coordinator import models as m
from lc_coordinator.models import AppSetting
from lc_coordinator.secret_store import SecretError, SecretProvider
from lc_coordinator.services.audit import emit_event

log = get_logger(component="notify")

LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "ALERT": 50}
DEFAULT_OPS = ("alert.", "job.finish", "job.fail", "job.validation_failed", "quota.exceeded", "quota.denied",
               "autoscale.", "worker.offline", "rollout.", "ha.")
BACKOFF_S = (10, 30, 120, 600, 1800)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
CURSOR_KEY = "notify_cursor"
KINDS = ("email", "telegram", "webhook")


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmailCfg(_Cfg):
    smtp_host: str = Field(min_length=1, max_length=255)
    smtp_port: int = Field(587, ge=1, le=65535)
    security: Literal["none", "starttls", "ssl"] = "starttls"
    username: str | None = None
    password_ref: str | None = None
    from_addr: str = Field(min_length=3, max_length=255)
    to_addrs: list[str] = Field(min_length=1, max_length=20)
    timeout_s: float = Field(10.0, gt=0, le=60)

    @field_validator("from_addr", "to_addrs")
    @classmethod
    def _addr(cls, v):
        for a in ([v] if isinstance(v, str) else v):
            if "@" not in a or any(c in a for c in "\r\n,;<> "):
                raise ValueError(f"некорректный адрес: {a!r}")
        return v


class TelegramCfg(_Cfg):
    bot_token_ref: str = Field(min_length=1, max_length=512)
    chat_id: str = Field(min_length=1, max_length=64)
    api_base: str = "https://api.telegram.org"
    timeout_s: float = Field(10.0, gt=0, le=60)


class WebhookCfg(_Cfg):
    url: str = Field(min_length=8, max_length=1024)
    format: Literal["generic", "slack", "discord"] = "generic"
    secret_ref: str | None = None
    timeout_s: float = Field(10.0, gt=0, le=60)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("url должен начинаться с http:// или https://")
        return v


SCHEMAS = {"email": EmailCfg, "telegram": TelegramCfg, "webhook": WebhookCfg}


def validate_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    if kind not in SCHEMAS:
        raise ValueError(f"неизвестный тип канала {kind!r}; доступны: {', '.join(KINDS)}")
    try:
        return SCHEMAS[kind].model_validate(config).model_dump()
    except ValidationError as e:
        raise ValueError("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())) from None


def public_channel(c: m.NotificationChannel) -> dict:
    """Представление для API: ссылки на секреты показываются, значения секретов недоступны в принципе."""
    return {"id": c.id, "name": c.name, "kind": c.kind, "config": c.config, "min_level": c.min_level,
            "ops": c.ops, "enabled": c.enabled, "created_at": c.created_at}


# ---------------------------------------------------------------- отправка

class DeliveryError(Exception):
    pass


def send_email(cfg: dict, subject: str, body: str, secrets: SecretProvider) -> None:
    c = EmailCfg.model_validate(cfg)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject.replace("\n", " ")[:200], c.from_addr, ", ".join(c.to_addrs)
    msg.set_content(body)
    try:
        password = secrets.get(c.password_ref).reveal() if c.password_ref else None
        if c.security == "ssl":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, timeout=c.timeout_s,
                                                  context=ssl.create_default_context())
        else:
            smtp = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=c.timeout_s)
        with smtp:
            smtp.ehlo()
            if c.security == "starttls":
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if c.username and password:
                smtp.login(c.username, password)
            smtp.send_message(msg)
    except SecretError as e:
        raise DeliveryError(str(e)) from None
    except (OSError, smtplib.SMTPException) as e:
        raise DeliveryError(f"SMTP: {type(e).__name__}") from None


def send_telegram(cfg: dict, subject: str, body: str, secrets: SecretProvider) -> None:
    c = TelegramCfg.model_validate(cfg)
    try:
        token = secrets.get(c.bot_token_ref).reveal()
    except SecretError as e:
        raise DeliveryError(str(e)) from None
    try:
        r = httpx.post(f"{c.api_base.rstrip('/')}/bot{token}/sendMessage", timeout=c.timeout_s,
                       json={"chat_id": c.chat_id, "text": f"{subject}\n\n{body}"[:4000], "disable_web_page_preview": True})
    except httpx.HTTPError as e:
        raise DeliveryError(f"Telegram: {type(e).__name__}") from None     # URL содержит токен — детали не раскрываем
    if r.status_code >= 300:
        raise DeliveryError(f"Telegram: HTTP {r.status_code}")


def webhook_payload(fmt: str, subject: str, body: str, level: str) -> dict:
    text = f"{subject}\n{body}"
    if fmt == "slack":
        return {"text": f"*{subject}*\n{body}"}
    if fmt == "discord":
        return {"content": text[:1900]}
    return {"source": "labcrawler", "level": level, "subject": subject, "body": body}


def send_webhook(cfg: dict, subject: str, body: str, secrets: SecretProvider, level: str = "INFO") -> None:
    c = WebhookCfg.model_validate(cfg)
    raw = json.dumps(webhook_payload(c.format, subject, body, level), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    try:
        if c.secret_ref:
            key = secrets.get(c.secret_ref).reveal().encode()
            headers["X-LC-Signature"] = "sha256=" + hmac.new(key, raw, hashlib.sha256).hexdigest()
    except SecretError as e:
        raise DeliveryError(str(e)) from None
    try:
        r = httpx.post(c.url, content=raw, headers=headers, timeout=c.timeout_s)
    except httpx.HTTPError as e:
        raise DeliveryError(f"webhook: {type(e).__name__}") from None
    if r.status_code >= 300:
        raise DeliveryError(f"webhook: HTTP {r.status_code}")


def send(channel: m.NotificationChannel, subject: str, body: str, level: str, secrets: SecretProvider) -> None:
    if channel.kind == "email":
        send_email(channel.config, subject, body, secrets)
    elif channel.kind == "telegram":
        send_telegram(channel.config, subject, body, secrets)
    elif channel.kind == "webhook":
        send_webhook(channel.config, subject, body, secrets, level)
    else:  # pragma: no cover
        raise DeliveryError(f"неизвестный тип канала {channel.kind}")


# ---------------------------------------------------------------- outbox

def _matches(ch: m.NotificationChannel, ev: m.Event) -> bool:
    if LEVELS.get(ev.level, 20) < LEVELS.get(ch.min_level, 30) and not (ev.op or "").startswith("alert."):
        return False
    prefixes = tuple(ch.ops) if ch.ops else DEFAULT_OPS
    return (ev.op or "").startswith(prefixes)


def _format(ev: m.Event) -> tuple[str, str]:
    prefix = {"ALERT": "[ALERT]", "ERROR": "[ERROR]", "WARNING": "[WARN]"}.get(ev.level, "[INFO]")
    subject = f"LabCrawler {prefix} {ev.op or ''}".strip()
    lines = [ev.message or "", ""]
    for k, v in (("задание", ev.job_id), ("сервер", ev.worker_id), ("блок", ev.chunk_id), ("код", ev.error_code),
                 ("время (UTC)", ev.ts.isoformat() if ev.ts else None)):
        if v:
            lines.append(f"{k}: {v}")
    return subject, "\n".join(lines).strip()


def collect(s: Session, batch: int = 200) -> int:
    """Новые события -> строки outbox для подходящих каналов; возвращает число созданных уведомлений."""
    cur = s.get(AppSetting, CURSOR_KEY)
    last = int((cur.value if cur else {}).get("event_id", 0))
    if cur is None:                                 # первый запуск: уведомляем только о событиях, происходящих сейчас
        last = int(s.scalar(select(func.coalesce(func.max(m.Event.id), 0))) or 0)
        s.add(AppSetting(key=CURSOR_KEY, value={"event_id": last}))
        s.flush()
        return 0
    channels = s.scalars(select(m.NotificationChannel).where(m.NotificationChannel.enabled.is_(True))).all()
    events = s.scalars(select(m.Event).where(m.Event.id > last).order_by(m.Event.id).limit(batch)).all()
    if not events:
        return 0
    created = 0
    for ev in events:
        for ch in channels:
            if _matches(ch, ev):
                subject, body = _format(ev)
                s.add(m.Notification(channel_id=ch.id, event_id=ev.id, subject=subject[:200], body=body, level=ev.level))
                created += 1
    cur.value = {"event_id": events[-1].id}
    s.flush()
    return created


def enqueue_test(s: Session, ch: m.NotificationChannel, text: str = "Проверка канала уведомлений LabCrawler") -> m.Notification:
    n = m.Notification(channel_id=ch.id, event_id=None, subject="LabCrawler [TEST] проверка канала", body=text, level="INFO")
    s.add(n)
    s.flush()
    return n


def deliver(s: Session, secrets: SecretProvider, now: datetime | None = None, limit: int = 50) -> dict[str, int]:
    now = now or s.scalar(select(func.clock_timestamp()))
    rows = s.scalars(select(m.Notification).where(m.Notification.status == "pending", m.Notification.next_try_at <= now)
                     .order_by(m.Notification.id).limit(limit).with_for_update(skip_locked=True)).all()
    out = {"sent": 0, "failed": 0, "retry": 0}
    for n in rows:
        ch = s.get(m.NotificationChannel, n.channel_id)
        if ch is None or not ch.enabled:
            n.status, n.last_error = "failed", "канал отключён или удалён"
            out["failed"] += 1
            continue
        n.attempts += 1
        try:
            send(ch, n.subject, n.body, n.level, secrets)
            n.status, n.sent_at, n.last_error = "sent", now, None
            out["sent"] += 1
        except (DeliveryError, ValidationError) as e:
            n.last_error = str(e)[:200]
            if n.attempts >= MAX_ATTEMPTS:
                n.status = "failed"
                out["failed"] += 1
                emit_event(s, level="ERROR", op="notify.failed", result="failed", error_code="delivery",
                           message=f"уведомление через канал {ch.name} не доставлено: {n.last_error}")
            else:
                n.next_try_at = now + timedelta(seconds=BACKOFF_S[n.attempts - 1])
                out["retry"] += 1
    s.flush()
    return out


def recent(s: Session, limit: int = 50) -> list[dict]:
    rows = s.execute(select(m.Notification, m.NotificationChannel.name).join(
        m.NotificationChannel, m.NotificationChannel.id == m.Notification.channel_id)
        .order_by(m.Notification.id.desc()).limit(limit)).all()
    return [{"id": n.id, "channel": name, "subject": n.subject, "status": n.status, "attempts": n.attempts,
             "last_error": n.last_error, "created_at": n.created_at, "sent_at": n.sent_at} for n, name in rows]
