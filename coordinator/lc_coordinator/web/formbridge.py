"""Мост между обычными HTML-формами и JSON-обработчиками интерфейса (сайт работает без JavaScript).

Браузер отправляет обычную форму (application/x-www-form-urlencoded). Мост на лету превращает её в JSON-запрос, который
понимают обработчики `/ui/*` и `/logout`, а JSON-ответ обработчика — в перенаправление с сообщением (шаблон «POST → redirect → GET»):

* поле `_csrf` становится заголовком X-CSRF-Token (защита от CSRF работает как раньше);
* пустые поля отбрасываются; имя `a::b` означает вложенное значение (`{"a": {"b": ...}}`) — так формы передают серверы и потоки;
* ответ `{ok, message, redirect|reload}` → 303 на нужную страницу с параметрами `flash` и `fok` (сообщение показывает шаблон);
* ответ с токеном регистрации (его нельзя класть в адрес страницы) → страница с токеном прямо в ответе, один раз;
* ответы-страницы (HTML) и запросы JSON (API, тесты) проходят без изменений.
"""
from __future__ import annotations

import html
import json
from urllib.parse import parse_qsl, quote, urlencode, urlparse

FORM = b"application/x-www-form-urlencoded"
MAX_BODY = 256 * 1024
FLASH_MAX = 400


def form_to_json(body: bytes) -> tuple[dict, str, str]:
    """(вложенный словарь без пустых значений, CSRF-токен, адрес возврата из поля _back)."""
    out: dict = {}
    csrf = ""
    back = ""
    for k, v in parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True):
        if k == "_csrf":
            csrf = v
            continue
        if k == "_back":
            back = v
            continue
        if v == "":
            continue
        cur = out
        parts = k.split("::")
        for p in parts[:-1]:
            nxt = cur.get(p)
            if not isinstance(nxt, dict):
                nxt = cur[p] = {}
            cur = nxt
        cur[parts[-1]] = v
    return out, csrf, back


def safe_back(referer: str | None, host: str | None) -> str:
    """Куда вернуть пользователя после действия: только путь и запрос с этого же сайта (без параметров сообщения)."""
    if not referer:
        return "/"
    u = urlparse(referer)
    if u.netloc and host and u.netloc != host:
        return "/"
    path = u.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return "/"
    pairs = [(k, v) for k, v in parse_qsl(u.query) if k not in ("flash", "fok")]
    return path + ("?" + urlencode(pairs) if pairs else "")


def with_flash(url: str, message: str, ok: bool) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}flash={quote(message[:FLASH_MAX])}&fok={1 if ok else 0}"


def token_page(message: str, tokens: dict[str, str], back: str) -> bytes:
    rows = "\n".join(f"{html.escape(k)}: {html.escape(v)}" for k, v in tokens.items())
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Токен регистрации · LabCrawler</title><link rel="stylesheet" href="/static/app.css"></head>
<body><main><div class="card login">
<h1>Токен регистрации</h1>
<p>{html.escape(message)}</p>
<p class="muted">Токен показывается один раз: скопируйте его сейчас. На сервере он нужен только при ручной установке агента.</p>
<pre class="mono card">{rows}</pre>
<p><a class="btn" href="{html.escape(back, quote=True)}">Продолжить →</a></p>
</div></main></body></html>""".encode("utf-8")


class FormBridge:
    """Чистое ASGI-промежуточное ПО (не буферизует остальные запросы)."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _applies(scope) -> bool:
        if scope["type"] != "http" or scope["method"] != "POST":
            return False
        path = scope["path"]
        return path.startswith("/ui/") or path == "/logout"

    async def __call__(self, scope, receive, send):
        if not self._applies(scope):
            return await self.app(scope, receive, send)
        headers = {k.lower(): v for k, v in scope["headers"]}
        if not headers.get(b"content-type", b"").startswith(FORM):
            return await self.app(scope, receive, send)

        body = b""
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            body += msg.get("body", b"")
            if len(body) > MAX_BODY:
                return await self._reply(send, 413, b"too large", "text/plain")
            if not msg.get("more_body"):
                break
        data, csrf, back_field = form_to_json(body)
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs = [(k, v) for k, v in scope["headers"] if k.lower() not in (b"content-type", b"content-length", b"x-csrf-token")]
        hdrs += [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode()),
                 (b"x-csrf-token", csrf.encode())]
        scope = {**scope, "headers": hdrs}
        sent = False

        async def recv():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return await receive()

        host = (headers.get(b"host") or b"").decode("latin-1")
        back = safe_back(("https://" + host + back_field) if back_field.startswith("/") and not back_field.startswith("//")
                         else (headers.get(b"referer") or b"").decode("latin-1") or None, host)
        start: dict = {}
        chunks: list[bytes] = []

        async def capture(msg):
            if msg["type"] == "http.response.start":
                start.update(msg)
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))
                if msg.get("more_body"):
                    return
                await self._finish(send, start, b"".join(chunks), back)

        await self.app(scope, recv, capture)

    async def _finish(self, send, start: dict, body: bytes, back: str) -> None:
        hdr = [(k, v) for k, v in start.get("headers", [])]
        ctype = next((v for k, v in hdr if k.lower() == b"content-type"), b"")
        status = start.get("status", 200)
        if not ctype.startswith(b"application/json"):
            # страница, файл или перенаправление: отдаём как есть
            await send({**start, "headers": hdr})
            await send({"type": "http.response.body", "body": body})
            return
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        ok = status < 400 and data.get("ok") is not False
        message = str(data.get("message") or data.get("detail") or ("Готово" if ok else f"Ошибка {status}"))
        if status == 401:
            location = "/login"
        elif ok and data.get("redirect"):
            location = with_flash(str(data["redirect"]), message, True) if data["redirect"] != "/login" else "/login"
        else:
            location = with_flash(back, message, ok)
        tokens = data.get("enrollment_tokens") or ({"token": data["enrollment_token"]} if data.get("enrollment_token") else None)
        if ok and tokens:
            page = token_page(message, tokens, str(data.get("redirect") or back))
            cookies = [(k, v) for k, v in hdr if k.lower() == b"set-cookie"]
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(page)).encode()),
                (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                (b"content-security-policy", b"default-src 'self'; script-src 'none'; style-src 'self'; frame-ancestors 'none'"),
                *cookies]})
            await send({"type": "http.response.body", "body": page})
            return
        out = [(k, v) for k, v in hdr if k.lower() == b"set-cookie"]
        out += [(b"location", location.encode("utf-8")), (b"content-length", b"0"), (b"cache-control", b"no-store")]
        await send({"type": "http.response.start", "status": 303, "headers": out})
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    async def _reply(send, status: int, body: bytes, ctype: str) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", ctype.encode()), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
