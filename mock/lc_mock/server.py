"""Управляемый mock-сервис, имитирующий kinescope.io (раздел 20).

Формат повторяет реальный сервис: `/{id}` -> 308 на `/{shortcode}` -> 200 HTML со `playerOptions`, JSON-LD и
oEmbed-ссылкой; несуществующий ID -> 404 "404 page not found". Расширение mock: блок
`<script type="application/json" id="mock-download">` с явным разрешением и прямой ссылкой на файл.

Запуск: uvicorn lc_mock.server:app --port 9000
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel

from lc_mock import hlsgen, sinks
from lc_mock.files import read_range
from lc_mock.scenarios import Rule, State, default_behavior, id_from_shortcode, shortcode

app = FastAPI(title="LabCrawler mock", docs_url=None, redoc_url=None)
state = State()
app.include_router(sinks.router)
app.router.on_startup.append(sinks.start_smtp)


def _json_in_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def page_html(i: int, base: str, title: str, allowed: bool, mime: str, size: int) -> str:
    vid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"mock-video-{i}"))
    state.vids[vid] = i
    code = shortcode(i)
    t = html.escape(title, quote=True)
    options = {
        "playlist": [{
            "sources": {
                "hls": {"segments": "fmp4", "selector": {"params": {"audio": "lang", "quality": "quality"},
                                                         "qualityMap": {"360": "360p", "480": "480p", "720": "720p"}},
                        "src": f"{base}/{vid}/master.m3u8"},
                "shakahls": {"src": f"{base}/{vid}/master.m3u8"},
            },
            "id": vid, "title": title,
            "posterInPreview": f"{base}/{vid}/poster/sm.jpg",
            "qualityLabels": {"360": {"label": "360p", "q": 360}, "480": {"label": "480p", "q": 480},
                              "720": {"label": "720p", "q": 720}},
            "frameRate": {"360": 25, "480": 25, "720": 25},
            "meta": {"folderId": str(uuid.uuid5(uuid.NAMESPACE_URL, "f")), "projectId": str(uuid.uuid5(uuid.NAMESPACE_URL, "p")),
                     "workspaceId": str(uuid.uuid5(uuid.NAMESPACE_URL, "w")), "type": "vod",
                     "duration": 6374.342, "url": f"{base}/{code}"},
        }],
        "behaviour": {"preload": False, "doNotTrack": True},
        "ui": {"playbackRateButton": True},
    }
    ld = {"@context": "https://schema.org", "@type": "VideoObject", "name": title, "duration": "PT1H46M14S",
          "embedUrl": f"{base}/embed/{vid}"}
    ext = {"download_allowed": allowed, "download_url": f"{base}/files/{i}.mp4" if allowed else None,
           "mime": mime, "size": size}
    return (
        "<!DOCTYPE html>\n<html xmlns:og=\"http://ogp.me/ns#\">\n  <head>\n    <meta charset=\"utf-8\" />\n"
        f"    <title>{t}</title>\n"
        f"    <meta name=\"twitter:title\" content=\"{t}\" />\n"
        f"    <meta name=\"twitter:player\" content=\"{base}/embed/{vid}\" />\n"
        "    <meta name=\"robots\" content=\"noindex\" />\n"
        f"    <link rel=\"alternate\" type=\"application/json+oembed\" href=\"{base}/oembed?url={base}/embed/{vid}&format=json\" />\n"
        "    <script>\nvar playerOptions = " + _json_in_script(options) + ";\n    </script>\n"
        "    <script type=\"application/ld+json\">\n" + _json_in_script(ld) + "\n    </script>\n"
        "    <script type=\"application/json\" id=\"mock-download\">" + _json_in_script(ext) + "</script>\n"
        "  </head>\n  <body><div id=\"app\"></div></body>\n</html>\n"
    )


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def _pre(request: Request, kind: str) -> Response | None:
    state.inflight += 1
    state.max_inflight = max(state.max_inflight, state.inflight)
    if state.cfg.latency_ms:
        await asyncio.sleep(state.cfg.latency_ms / 1000)
    if state.over_limit():
        state.inflight -= 1
        state.record(429, kind)
        return PlainTextResponse("Too Many Requests", status_code=429,
                                 headers={"Retry-After": str(state.cfg.rate_retry_after)})
    return None


def _done(status: int, kind: str) -> None:
    state.inflight = max(0, state.inflight - 1)
    state.record(status, kind)


async def handle_id(i: int, request: Request, via_code: bool) -> Response:
    kind = "page"
    early = await _pre(request, kind)
    if early:
        return early
    rule = state.rule_for(i)
    if rule:
        action, params = rule.action, dict(rule.params)
    else:
        action, params = default_behavior(i)
    if action == "delay":
        await asyncio.sleep(float(params.get("seconds", 1)))
        action, params = default_behavior(i)
    if action in ("404", "403", "500"):
        status = int(action)
        _done(status, kind)
        return PlainTextResponse({404: "404 page not found", 403: "forbidden", 500: "internal error"}[status], status_code=status)
    if action == "429":
        _done(429, kind)
        return PlainTextResponse("Too Many Requests", status_code=429,
                                 headers={"Retry-After": str(params.get("retry_after", 1))})
    if action == "drop":
        async def broken():
            yield b"<!DOCTYPE html><html><head>"
            await asyncio.sleep(0.01)
            raise ConnectionResetError("mock: обрыв соединения")
        _done(200, kind)
        return StreamingResponse(broken(), media_type="text/html", headers={"Content-Length": "100000"})
    # найден
    if not via_code:
        _done(308, kind)
        return RedirectResponse(f"/{shortcode(i)}", status_code=308)
    allowed = bool(params.get("allowed", True))
    title = params.get("title", f"Mock video {i}")
    body = page_html(i, _base(request), title, allowed, params.get("mime", "video/mp4"), int(params.get("size", state.size_of(i))))
    if action == "slow_body":
        async def slow():
            data = body.encode()
            for k in range(0, len(data), 512):
                yield data[k:k + 512]
                await asyncio.sleep(float(params.get("pause", 0.2)))
        _done(200, kind)
        return StreamingResponse(slow(), media_type="text/html; charset=utf-8", headers={"Content-Length": str(len(body.encode()))})
    _done(200, kind)
    return Response(body, media_type="text/html; charset=utf-8")


# ----------------------------------------------------------------------- админ-API

class RuleIn(BaseModel):
    match: dict[str, Any]
    action: str
    params: dict[str, Any] = {}


class ConfigIn(BaseModel):
    hls_mode: str | None = None
    hls_segments: int | None = None
    hls_segment_bytes: int | None = None
    hls_init_bytes: int | None = None
    range_enabled: bool | None = None
    file_size: int | None = None
    file_sizes: dict[int, int] | None = None
    drop_after: int | None = None
    drop_once: bool | None = None
    slow_bps: int | None = None
    latency_ms: int | None = None
    rate_rps: float | None = None
    rate_retry_after: int | None = None
    content_groups: int | None = None


class RateIn(BaseModel):
    rps: float | None
    retry_after: int = 1


@app.post("/_admin/rules")
def add_rules(rules: list[RuleIn] | RuleIn):
    for r in (rules if isinstance(rules, list) else [rules]):
        if r.action not in ("200", "found", "404", "403", "429", "500", "delay", "drop", "slow_body", "hls"):
            return JSONResponse({"error": f"неизвестное действие {r.action}"}, status_code=422)
        act = "found" if r.action in ("200", "hls") else r.action
        if r.action == "hls":   # найден, прямой ссылки на файл нет; поток HLS в режиме params.mode
            r.params = {"allowed": False, **r.params, "hls_mode": r.params.get("mode", "open")}
        state.rules.append(Rule(r.match, act, r.params))
    return {"rules": len(state.rules)}


@app.post("/_admin/config")
def set_config(c: ConfigIn):
    for k, v in c.model_dump(exclude_unset=True).items():
        setattr(state.cfg, k, v)
    return {"ok": True}


@app.post("/_admin/rate_limit")
def set_rate(r: RateIn):
    state.cfg.rate_rps, state.cfg.rate_retry_after = r.rps, r.retry_after
    state.window.clear()
    return {"ok": True}


@app.post("/_admin/reset")
def reset():
    state.reset()
    return {"ok": True}


@app.get("/_admin/stats")
def stats(window: int = 5):
    now = int(time.time())
    recent = sum(state.timeline[t]["requests"] for t in range(now - window, now + 1) if t in state.timeline)
    r429 = sum(state.timeline[t]["429"] for t in range(now - window, now + 1) if t in state.timeline)
    return {"total": state.total, "by_status": {str(k): v for k, v in state.by_status.items()},
            "by_kind": dict(state.by_path), "recent_rps": recent / max(1, window), "recent_429": r429,
            "max_inflight": state.max_inflight,
            "timeline": [{"t": t, **dict(c)} for t, c in sorted(state.timeline.items())]}


@app.get("/_admin/health")
def health():
    return {"ok": True}


# ----------------------------------------------------------------------- файлы

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


@app.api_route("/files/{fid}.mp4", methods=["GET", "HEAD"])
async def get_file(fid: int, request: Request):
    return await serve_blob(request, fid, state.size_of(fid), "file", "video/mp4")


def content_id(fid: int) -> int:
    """Идентификатор содержимого: при content_groups>0 разные ID отдают одинаковые файлы (проверка дедупликации)."""
    g = state.cfg.content_groups
    return (fid // 10) % g if g else fid


async def serve_blob(request: Request, fid: int, size: int, kind: str, mime: str) -> Response:
    """Отдача детерминированных байтов с поддержкой Range/HEAD, обрывов и ограничения скорости."""
    early = await _pre(request, kind)
    if early:
        return early
    etag = f'"{fid}-{size}{state.cfg.etag_salt}"'
    headers = {"ETag": etag, "Content-Type": mime}
    if state.cfg.range_enabled:
        headers["Accept-Ranges"] = "bytes"
    start, end, status = 0, size - 1, 200
    rng = request.headers.get("range")
    if rng and state.cfg.range_enabled:
        if_range = request.headers.get("if-range")
        if if_range is None or if_range == etag:
            m = _RANGE.match(rng.strip())
            if not m or (m.group(1) == "" and m.group(2) == ""):
                _done(416, kind)
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            a, b = m.group(1), m.group(2)
            if a == "":
                start, end = max(0, size - int(b)), size - 1
            else:
                start = int(a)
                end = min(int(b), size - 1) if b else size - 1
            if start >= size or start > end:
                _done(416, kind)
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)
    if request.method == "HEAD":
        _done(status, kind)
        return Response(status_code=status, headers=headers)

    limit = None
    if state.cfg.drop_after is not None and not (state.cfg.drop_once and fid in state.dropped_ids):
        limit = state.cfg.drop_after
        state.dropped_ids.add(fid)
    slow = state.cfg.slow_bps

    async def body():
        sent = 0
        try:
            for part in read_range(content_id(fid) if kind == "file" else fid, start, end, step=16 * 1024):
                if limit is not None and sent + len(part) > limit:
                    yield part[: max(0, limit - sent)]
                    raise ConnectionResetError("mock: обрыв загрузки")
                yield part
                sent += len(part)
                if slow:
                    await asyncio.sleep(len(part) / slow)
        finally:
            state.inflight = max(0, state.inflight - 1)

    state.record(status, kind)
    return StreamingResponse(body(), status_code=status, headers=headers)


# ----------------------------------------------------------------------- HLS (как у реального сервиса)

def _hls_mode(i: int) -> str:
    rule = state.rule_for(i)
    if rule and rule.params.get("hls_mode"):
        return rule.params["hls_mode"]
    return state.cfg.hls_mode


def _split_track(name: str) -> tuple[str, int]:
    track, _, q = name.partition("_")
    return track, int(q or 0)


@app.get("/{vid}/master.m3u8")
async def hls_master(vid: str, request: Request):
    i = state.vids.get(vid)
    early = await _pre(request, "hls")
    if early:
        return early
    if i is None:
        _done(404, "hls")
        return PlainTextResponse("404 page not found", status_code=404)
    mode = _hls_mode(i)
    if mode == "forbidden":
        _done(403, "hls")
        return PlainTextResponse("forbidden", status_code=403)
    if mode == "missing":
        _done(404, "hls")
        return PlainTextResponse("404 page not found", status_code=404)
    _done(200, "hls")
    return PlainTextResponse(hlsgen.master(_base(request), vid), media_type="application/vnd.apple.mpegurl")


@app.get("/{vid}/media.m3u8")
async def hls_media(vid: str, request: Request, quality: int = 720, type: str = "video", lang: str = "und"):
    i = state.vids.get(vid)
    early = await _pre(request, "hls")
    if early:
        return early
    if i is None:
        _done(404, "hls")
        return PlainTextResponse("404 page not found", status_code=404)
    mode = _hls_mode(i)
    c = state.cfg
    _done(200, "hls")
    text = hlsgen.media(_base(request), i, type, quality, mode, c.hls_segments, c.hls_segment_bytes, c.hls_init_bytes)
    return PlainTextResponse(text, media_type="application/vnd.apple.mpegurl")


@app.api_route("/assets/{i}/{name}.mp4", methods=["GET", "HEAD"])
async def hls_asset(i: int, name: str, request: Request):
    if _hls_mode(i) == "asset_forbidden":
        state.record(403, "asset")
        return PlainTextResponse("forbidden", status_code=403)
    track, q = _split_track(name)
    c = state.cfg
    size = hlsgen.asset_size(c.hls_segments, c.hls_segment_bytes, c.hls_init_bytes)
    return await serve_blob(request, hlsgen.track_fid(i, track, q), size, "asset", "video/mp4")


@app.api_route("/seg/{i}/{name}/{part}", methods=["GET", "HEAD"])
async def hls_segment(i: int, name: str, part: str, request: Request):
    if _hls_mode(i) == "asset_forbidden":
        state.record(403, "asset")
        return PlainTextResponse("forbidden", status_code=403)
    track, q = _split_track(name)
    c = state.cfg
    sizes = hlsgen.seg_sizes(c.hls_segments, c.hls_segment_bytes, c.hls_init_bytes)
    idx = 0 if part == "init.mp4" else int(part.split(".")[0]) + 1
    fid = hlsgen.track_fid(i, track, q) * 1000 + idx
    return await serve_blob(request, fid, sizes[idx], "asset", "video/mp4")


# ----------------------------------------------------------------------- публичные страницы (в конце!)

@app.get("/{ident}")
async def page(ident: str, request: Request):
    if ident.isdigit() and len(ident) < 20:
        return await handle_id(int(ident), request, via_code=False)
    i = id_from_shortcode(ident)
    if i is None:
        state.record(404, "page")
        return PlainTextResponse("404 page not found", status_code=404)
    return await handle_id(i, request, via_code=True)
