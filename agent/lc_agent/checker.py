"""Проверка идентификатора (раздел 7) и решение «можно ли скачивать» до загрузки.

Шаги: URL -> запрос с таймаутом -> анализ статуса -> классификация -> метаданные -> постановка в очередь
загрузки (только если скачивание явно разрешено) -> результат.
401/403 фиксируются как `forbidden` одним запросом: никаких попыток обхода.
"""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import httpx

from lc_agent.parsers.kinescope import PageMeta, ParseError, parse_page
from lc_agent.ratelimit import Limiters
from lc_common.retry import classify_status, parse_retry_after, retry_delay
from lc_common.schemas import ItemResult

MAX_BODY = 2 * 1024 * 1024
REDIRECT_CODES = {301, 302, 303, 307, 308}


@dataclass
class CheckCfg:
    url_template: str = "http://kinescope.io/{id}"
    allowed_hosts: list[str] = field(default_factory=lambda: ["kinescope.io"])
    download_hosts: list[str] | None = None
    timeout: float = 20.0
    max_retries: int = 4
    retry_base: float = 1.0
    retry_max: float = 60.0
    max_redirects: int = 5
    user_agent: str = "labcrawler/1.0 (educational distributed crawler)"

    @classmethod
    def from_desired(cls, d: dict) -> "CheckCfg":
        return cls(
            url_template=d.get("url_template", cls.url_template), allowed_hosts=d.get("allowed_hosts") or ["kinescope.io"],
            timeout=float(d.get("request_timeout_seconds", 20)), max_retries=int(d.get("max_retries", 4)),
            retry_base=float(d.get("retry_base_delay_seconds", 1.0)), retry_max=float(d.get("retry_max_delay_seconds", 60.0)),
        )


@dataclass
class DownloadPlan:
    item_id: int
    url: str
    mime: str
    size: int | None
    etag: str | None
    accept_ranges: bool
    title: str


@dataclass
class CheckOutcome:
    result: ItemResult
    plan: DownloadPlan | None = None
    retries: int = 0
    statuses: list[int | None] = field(default_factory=list)


class Blocked(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def host_allowed(url: str, allowed: list[str]) -> bool:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    h = p.hostname.lower()
    return any(h == a.lower() or h.endswith("." + a.lower()) for a in allowed)


async def _request(client: httpx.AsyncClient, method: str, url: str, cfg: CheckCfg, limiter, limiters: Limiters,
                   extra_headers: dict | None = None) -> tuple[httpx.Response, str, bytes]:
    """Один запрос с ограничением частоты и соединений; тело ограничено MAX_BODY."""
    await limiter.acquire()
    async with limiters.conns:
        headers = {"User-Agent": cfg.user_agent, **(extra_headers or {})}
        async with client.stream(method, url, headers=headers, timeout=cfg.timeout, follow_redirects=False) as r:
            body = bytearray()
            if method != "HEAD":
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise ParseError("слишком большой ответ")
            limiter.record(r.status_code)
            return r, url, bytes(body)


async def _follow(client, method, url, cfg: CheckCfg, limiter, limiters, hosts: list[str]):
    """Запрос с ручной обработкой редиректов: каждый хост проверяется по белому списку."""
    cur = url
    for _ in range(cfg.max_redirects + 1):
        if not host_allowed(cur, hosts):
            raise Blocked("redirect_blocked")
        r, _, body = await _request(client, method, cur, cfg, limiter, limiters)
        if r.status_code in REDIRECT_CODES and r.headers.get("location"):
            cur = urljoin(cur, r.headers["location"])
            continue
        return r, cur, body
    raise Blocked("too_many_redirects")


def _result(i: int, status: str, reason: str | None = None, http: int | None = None, attempts: int = 1,
            url: str | None = None, meta: PageMeta | None = None, final_url: str | None = None) -> ItemResult:
    r = ItemResult(external_id=i, status=status, reason_code=reason, http_status=http, attempts=attempts, source_url=url)
    if meta is not None:
        r.title, r.discovered_at = meta.title, datetime.now(timezone.utc)
        r.download_url, r.mime, r.size = meta.direct_url, meta.mime, meta.size
        r.extra = {"video_uuid": meta.video_uuid, "duration_s": meta.duration_s, "qualities": meta.qualities,
                   "hls_url": meta.hls_url, "poster_url": meta.poster_url, "final_url": final_url or meta.page_url,
                   **meta.extra}
    return r


async def check_id(client: httpx.AsyncClient, i: int, cfg: CheckCfg, limiters: Limiters, *,
                   sleep=asyncio.sleep, rng: random.Random | None = None, on_retry=None) -> CheckOutcome:
    url = cfg.url_template.replace("{id}", str(i))
    out = CheckOutcome(result=_result(i, "failed", "unknown", url=url))
    attempt = 0
    while True:
        attempt += 1
        status: int | None = None
        reason = "network_error"
        retry_after: float | None = None
        try:
            r, final_url, body = await _follow(client, "GET", url, cfg, limiters.check, limiters, cfg.allowed_hosts)
            status = r.status_code
            out.statuses.append(status)
            cls = classify_status(status)
            if cls == "ok":
                return await _decide(client, i, url, final_url, body, r, cfg, limiters, attempt, out, rng, sleep)
            if cls == "not_found":
                out.result = _result(i, "not_found", None, status, attempt, url)
                return out
            if cls == "forbidden":   # без повторов и обходов
                out.result = _result(i, "forbidden", f"http_{status}", status, attempt, url)
                return out
            if cls == "fatal":
                out.result = _result(i, "failed", f"http_{status}", status, attempt, url)
                return out
            reason = "rate_limited" if cls == "rate_limited" else f"http_{status}"
            if cls == "rate_limited":
                retry_after = parse_retry_after(r.headers.get("retry-after"), datetime.now(timezone.utc))
                if retry_after is not None:
                    limiters.check.pause_for(retry_after)
        except Blocked as b:
            out.result = _result(i, "failed", b.code, None, attempt, url)
            return out
        except ParseError as e:
            out.result = _result(i, "failed", "parse_error", status, attempt, url)
            return out
        except httpx.HTTPError:
            out.statuses.append(None)
            limiters.check.record(None)
            reason = "network_error"
        # повторная попытка
        if attempt > cfg.max_retries:
            final = "rate_limited" if reason == "rate_limited" else "failed"
            out.result = _result(i, final, "retries_exhausted", status, attempt, url)
            return out
        delay = retry_delay(attempt - 1, cfg.retry_base, cfg.retry_max, rng)
        if retry_after is not None:
            delay = max(delay, retry_after)
        out.retries += 1
        if on_retry:
            on_retry(i, status, attempt, delay)
        await sleep(delay)


async def _decide(client, i, url, final_url, body, r, cfg: CheckCfg, limiters, attempt, out: CheckOutcome, rng, sleep):
    try:
        meta = parse_page(body.decode(r.encoding or "utf-8", errors="replace"))
    except ParseError:
        out.result = _result(i, "failed", "parse_error", r.status_code, attempt, url)
        return out
    meta.page_url = meta.page_url or final_url
    if not meta.download_allowed or not meta.direct_url:
        out.result = _result(i, "skipped", "download_not_allowed", r.status_code, attempt, url, meta, final_url)
        return out
    dl_hosts = cfg.download_hosts or cfg.allowed_hosts
    if not host_allowed(meta.direct_url, dl_hosts):
        out.result = _result(i, "skipped", "download_host_blocked", r.status_code, attempt, url, meta, final_url)
        return out
    # предпроверка файла: HEAD (тип, размер, поддержка Range)
    try:
        hr, _, _ = await _follow(client, "HEAD", meta.direct_url, cfg, limiters.download, limiters, dl_hosts)
    except Blocked as b:
        out.result = _result(i, "skipped", "download_host_blocked" if b.code == "redirect_blocked" else b.code,
                             r.status_code, attempt, url, meta, final_url)
        return out
    except httpx.HTTPError:
        out.result = _result(i, "failed", "preflight_network_error", r.status_code, attempt, url, meta, final_url)
        return out
    cls = classify_status(hr.status_code)
    if cls in ("forbidden",):
        out.result = _result(i, "forbidden", f"file_http_{hr.status_code}", hr.status_code, attempt, url, meta, final_url)
        return out
    if cls != "ok":
        res = _result(i, "failed" if cls != "rate_limited" else "rate_limited", f"preflight_http_{hr.status_code}",
                      hr.status_code, attempt, url, meta, final_url)
        out.result = res
        return out
    mime = (hr.headers.get("content-type") or meta.mime or "").split(";")[0].strip().lower()
    length = hr.headers.get("content-length")
    size = int(length) if length and length.isdigit() else meta.size
    if not mime.startswith("video/"):
        out.result = _result(i, "skipped", "bad_mime", r.status_code, attempt, url, meta, final_url)
        return out
    if size == 0:
        out.result = _result(i, "skipped", "empty", r.status_code, attempt, url, meta, final_url)
        return out
    res = _result(i, "download_queued", None, r.status_code, attempt, url, meta, final_url)
    res.mime, res.size = mime, size
    out.result = res
    out.plan = DownloadPlan(
        item_id=i, url=meta.direct_url, mime=mime, size=size, etag=hr.headers.get("etag"),
        accept_ranges=hr.headers.get("accept-ranges", "").lower() == "bytes", title=meta.title)
    return out
