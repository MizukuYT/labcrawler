"""Проверка идентификатора (раздел 7) и решение «можно ли скачивать» до загрузки.

Шаги: URL -> запрос с таймаутом -> анализ статуса -> классификация -> метаданные -> постановка в очередь
загрузки (только если скачивание явно разрешено) -> результат.
401/403 фиксируются как `forbidden` одним запросом: никаких попыток обхода.
"""
from __future__ import annotations

import asyncio
import random
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import httpx

from lc_agent.parsers.kinescope import PageMeta, ParseError, parse_page
from lc_agent.ratelimit import Limiters
from lc_common.retry import classify_status, parse_retry_after, retry_delay
from lc_common.schemas import ItemResult

MAX_BODY = 2 * 1024 * 1024
MAX_PLAYLIST = 32 * 1024 * 1024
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
    download_policy: str = "explicit_only"   # explicit_only | open_streams
    hls_max_height: int | None = None
    user_agent: str = "labcrawler/1.0 (educational distributed crawler)"

    @classmethod
    def from_desired(cls, d: dict) -> "CheckCfg":
        return cls(
            url_template=d.get("url_template", cls.url_template), allowed_hosts=d.get("allowed_hosts") or ["kinescope.io"],
            timeout=float(d.get("request_timeout_seconds", 20)), max_retries=int(d.get("max_retries", 4)),
            retry_base=float(d.get("retry_base_delay_seconds", 1.0)), retry_max=float(d.get("retry_max_delay_seconds", 60.0)),
            download_policy=d.get("download_policy") or "explicit_only", hls_max_height=d.get("hls_max_height"),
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
    kind: str = "file"                      # file | hls
    tracks: list | None = None              # для hls: дорожки и их запросы
    fingerprint: str | None = None
    duration: float | None = None
    height: int | None = None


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
                   extra_headers: dict | None = None, max_body: int = MAX_BODY) -> tuple[httpx.Response, str, bytes]:
    """Один запрос с ограничением частоты и соединений; тело ограничено MAX_BODY."""
    await limiter.acquire()
    async with limiters.conns:
        headers = {"User-Agent": cfg.user_agent, **(extra_headers or {})}
        async with client.stream(method, url, headers=headers, timeout=cfg.timeout, follow_redirects=False) as r:
            body = bytearray()
            if method != "HEAD":
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > max_body:
                        raise ParseError("слишком большой ответ")
            limiter.record(r.status_code)
            return r, url, bytes(body)


async def _follow(client, method, url, cfg: CheckCfg, limiter, limiters, hosts: list[str],
                  extra_headers: dict | None = None, max_body: int = MAX_BODY):
    """Запрос с ручной обработкой редиректов: каждый хост проверяется по белому списку."""
    cur = url
    for _ in range(cfg.max_redirects + 1):
        if not host_allowed(cur, hosts):
            raise Blocked("redirect_blocked")
        r, _, body = await _request(client, method, cur, cfg, limiter, limiters, extra_headers, max_body)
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
    except (ParseError, AttributeError, TypeError, KeyError, ValueError):       # непонятная страница — итог по одному ID, а не падение блока
        out.result = _result(i, "failed", "parse_error", r.status_code, attempt, url)
        return out
    meta.page_url = meta.page_url or final_url
    if not meta.download_allowed or not meta.direct_url:
        if cfg.download_policy == "open_streams" and meta.hls_url:
            return await _decide_hls(client, i, url, final_url, r, meta, cfg, limiters, attempt, out, rng, sleep)
        out.result = _result(i, "skipped", "download_not_allowed", r.status_code, attempt, url, meta, final_url)
        return out
    dl_hosts = cfg.download_hosts or cfg.allowed_hosts
    if not host_allowed(meta.direct_url, dl_hosts):
        out.result = _result(i, "skipped", "download_host_blocked", r.status_code, attempt, url, meta, final_url)
        return out
    # предпроверка файла: HEAD (тип, размер, поддержка Range). Временные сбои (сеть, 429, 5xx) повторяются так же, как и проверка
    # страницы: с экспоненциальной задержкой, jitter и Retry-After (раздел 9, 13); окончательная ошибка — только после лимита повторов
    tries = 0
    while True:
        tries += 1
        hr = None
        retry_after: float | None = None
        try:
            hr, _, _ = await _follow(client, "HEAD", meta.direct_url, cfg, limiters.download, limiters, dl_hosts)
        except Blocked as b:
            out.result = _result(i, "skipped", "download_host_blocked" if b.code == "redirect_blocked" else b.code,
                                 r.status_code, attempt, url, meta, final_url)
            return out
        except httpx.HTTPError:
            limiters.download.record(None)
        cls = classify_status(hr.status_code) if hr is not None else "network"
        if cls not in ("network", "rate_limited", "retryable") or tries > cfg.max_retries:
            break
        if cls == "rate_limited":
            retry_after = parse_retry_after(hr.headers.get("retry-after"), datetime.now(timezone.utc))
            if retry_after is not None:
                limiters.download.pause_for(retry_after)
        delay = retry_delay(tries - 1, cfg.retry_base, cfg.retry_max, rng)
        if retry_after is not None:
            delay = max(delay, retry_after)
        out.retries += 1
        await sleep(delay)
    if hr is None:
        out.result = _result(i, "failed", "preflight_network_error", r.status_code, attempt, url, meta, final_url)
        return out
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


HLS_REASONS = {
    "stream_forbidden": ("forbidden", "stream_forbidden"),     # 401/403/407/451 на плейлисте: без повторов и обходов
    "stream_missing": ("skipped", "stream_missing"),
    "protected_stream": ("skipped", "protected_stream"),       # шифрование/DRM: не расшифровываем
    "live_stream": ("skipped", "live_stream"),
    "hls_parse_error": ("failed", "hls_parse_error"),
    "hls_http_error": ("failed", "hls_http_error"),
}


async def _decide_hls(client, i, url, final_url, r, meta: PageMeta, cfg: CheckCfg, limiters, attempt, out: CheckOutcome,
                      rng, sleep):
    """Политика open_streams: разрешено то, что сервис открыто отдаёт анонимному клиенту (200, VOD, без шифрования/DRM).

    Любой отказ (401/403/…), шифрование, DRM, прямой эфир — материал пропускается или помечается недоступным. Заголовки
    (Referer/Origin/Cookie) не подменяются, расшифровка не выполняется, после 403 повторов нет.
    """
    from lc_agent import hls

    st = r.status_code
    dl_hosts = cfg.download_hosts or cfg.allowed_hosts
    if meta.protected:
        out.result = _result(i, "skipped", "protected_stream", st, attempt, url, meta, final_url)
        return out
    if not host_allowed(meta.hls_url, dl_hosts):
        out.result = _result(i, "skipped", "download_host_blocked", st, attempt, url, meta, final_url)
        return out

    async def fetch(u: str):
        resp, _, body = await _follow(client, "GET", u, cfg, limiters.download, limiters, dl_hosts, max_body=MAX_PLAYLIST)
        return resp.status_code, body.decode(resp.encoding or "utf-8", errors="replace")

    tries = 0
    while True:
        tries += 1
        try:
            plan = await hls.plan_stream(fetch, meta.hls_url, cfg.hls_max_height)
            break
        except hls.HlsError as e:
            if e.code in ("rate_limited", "retryable") and tries <= cfg.max_retries:
                await sleep(retry_delay(tries - 1, cfg.retry_base, cfg.retry_max, rng))
                continue
            fallback = ("rate_limited", "retries_exhausted") if e.code == "rate_limited" else ("failed", "retries_exhausted")
            status, reason = HLS_REASONS.get(e.code, fallback)
            out.result = _result(i, status, reason, st, attempt, url, meta, final_url)
            return out
        except Blocked as b:
            out.result = _result(i, "skipped", "download_host_blocked" if b.code == "redirect_blocked" else b.code,
                                 st, attempt, url, meta, final_url)
            return out
        except (httpx.HTTPError, ParseError):
            if tries <= cfg.max_retries:
                await sleep(retry_delay(tries - 1, cfg.retry_base, cfg.retry_max, rng))
                continue
            out.result = _result(i, "failed", "preflight_network_error", st, attempt, url, meta, final_url)
            return out
    mime = "video/mp4" if plan.tracks[0].kind == "fmp4" else "video/mp2t"
    res = _result(i, "download_queued", None, st, attempt, url, meta, final_url)
    res.download_url, res.mime, res.size = meta.hls_url, mime, plan.est_size
    res.extra = {**(res.extra or {}), "hls": {"height": plan.height, "bandwidth": plan.bandwidth,
                                              "duration_s": plan.duration, "tracks": [t.name for t in plan.tracks]}}
    out.result = res
    out.plan = DownloadPlan(item_id=i, url=meta.hls_url, mime=mime, size=plan.est_size, etag=plan.fingerprint,
                            accept_ranges=True, title=meta.title, kind="hls", tracks=[asdict(t) for t in plan.tracks],
                            fingerprint=plan.fingerprint, duration=plan.duration, height=plan.height)
    return out
