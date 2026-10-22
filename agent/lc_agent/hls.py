"""HLS: разбор плейлистов, план загрузки, загрузка дорожек и склейка (политика `open_streams`).

Что считается «разрешённой» загрузкой: поток, который сервис **открыто отдаёт анонимному клиенту** без какой-либо защиты:
HTTP 200 без авторизации, VOD (`#EXT-X-ENDLIST`), без шифрования и DRM. Если сервис отвечает 401/403/407/451, поток
зашифрован (`#EXT-X-KEY` с METHOD != NONE), объявлен DRM или это прямой эфир — материал пропускается/помечается как
недоступный. Никаких обходов: ни подмены заголовков (Referer/Origin/Cookie), ни расшифровки, ни повторов после 403.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

import httpx


class HlsError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


# --------------------------------------------------------------------------------------------- разбор плейлистов

@dataclass
class Variant:
    uri: str
    bandwidth: int = 0
    width: int = 0
    height: int = 0
    audio_group: str | None = None
    codecs: str | None = None


@dataclass
class AudioMedia:
    group: str
    uri: str
    default: bool = False
    name: str = ""
    language: str = ""


@dataclass
class Master:
    variants: list[Variant] = field(default_factory=list)
    audio: list[AudioMedia] = field(default_factory=list)
    protected: bool = False


@dataclass
class Seg:
    url: str
    start: int | None = None
    length: int | None = None       # None: файл целиком
    duration: float = 0.0


@dataclass
class MediaPlaylist:
    init: Seg | None = None
    segments: list[Seg] = field(default_factory=list)
    endlist: bool = False
    vod: bool = False
    protected: bool = False
    total_duration: float = 0.0


_ATTR = re.compile(r'([A-Z0-9\-]+)=("[^"]*"|[^,]*)')


def _attrs(line: str) -> dict[str, str]:
    body = line.split(":", 1)[1] if ":" in line else ""
    return {k: v.strip('"') for k, v in _ATTR.findall(body)}


def _is_protected_key(line: str) -> bool:
    a = _attrs(line)
    method = a.get("METHOD", "NONE").upper()
    return method != "NONE"


def parse_master(text: str, base_url: str) -> Master:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise HlsError("hls_parse_error", "это не плейлист HLS")
    m = Master()
    pending: dict[str, str] | None = None
    for ln in lines[1:]:
        if ln.startswith("#EXT-X-SESSION-KEY") or ln.startswith("#EXT-X-KEY"):
            if _is_protected_key(ln):
                m.protected = True
        elif ln.startswith("#EXT-X-MEDIA:"):
            a = _attrs(ln)
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                m.audio.append(AudioMedia(group=a.get("GROUP-ID", ""), uri=urljoin(base_url, a["URI"]),
                                          default=a.get("DEFAULT", "NO") == "YES", name=a.get("NAME", ""),
                                          language=a.get("LANGUAGE", "")))
        elif ln.startswith("#EXT-X-STREAM-INF:"):
            pending = _attrs(ln)
        elif not ln.startswith("#") and pending is not None:
            res = pending.get("RESOLUTION", "0x0").split("x")
            w, h = (int(res[0]), int(res[1])) if len(res) == 2 and all(p.isdigit() for p in res) else (0, 0)
            m.variants.append(Variant(uri=urljoin(base_url, ln), bandwidth=int(pending.get("BANDWIDTH", "0") or 0),
                                      width=w, height=h, audio_group=pending.get("AUDIO"), codecs=pending.get("CODECS")))
            pending = None
    return m


def parse_media(text: str, base_url: str) -> MediaPlaylist:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise HlsError("hls_parse_error", "это не плейлист HLS")
    pl = MediaPlaylist()
    dur = 0.0
    byterange: str | None = None
    last_end: dict[str, int] = {}

    def resolve_range(url: str, spec: str) -> tuple[int, int]:
        """BYTERANGE=<длина>[@<смещение>]; без смещения — продолжение предыдущего диапазона того же файла."""
        if "@" in spec:
            n, off = spec.split("@", 1)
            start = int(off)
        else:
            n, start = spec, last_end.get(url, 0)
        length = int(n)
        last_end[url] = start + length
        return start, length

    for ln in lines[1:]:
        if ln.startswith("#EXT-X-KEY") or ln.startswith("#EXT-X-SESSION-KEY"):
            if _is_protected_key(ln):
                pl.protected = True
        elif ln.startswith("#EXT-X-PLAYLIST-TYPE:"):
            pl.vod = ln.split(":", 1)[1].strip().upper() == "VOD"
        elif ln.startswith("#EXT-X-ENDLIST"):
            pl.endlist = True
        elif ln.startswith("#EXT-X-MAP:"):
            a = _attrs(ln)
            if "URI" in a:
                url = urljoin(base_url, a["URI"])
                st, ln_ = (None, None)
                if a.get("BYTERANGE"):
                    st, ln_ = resolve_range(url, a["BYTERANGE"])
                pl.init = Seg(url=url, start=st, length=ln_)
        elif ln.startswith("#EXTINF:"):
            try:
                dur = float(ln.split(":", 1)[1].split(",")[0])
            except ValueError:
                dur = 0.0
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            byterange = ln.split(":", 1)[1].strip()
        elif not ln.startswith("#"):
            url = urljoin(base_url, ln)
            seg = Seg(url=url, duration=dur)
            if byterange:
                seg.start, seg.length = resolve_range(url, byterange)
            byterange = None
            pl.segments.append(seg)
            pl.total_duration += dur
            dur = 0.0
    if not pl.segments:
        raise HlsError("hls_parse_error", "в плейлисте нет сегментов")
    return pl


def pick_variant(m: Master, max_height: int | None = None) -> Variant:
    cands = [v for v in m.variants if not max_height or v.height <= max_height or v.height == 0] or m.variants
    if not cands:
        # пустой мастер-плейлист (`#EXTM3U` без вариантов) отдают записи эфиров, которые ещё не начались или недоступны:
        # скачивать нечего, это не ошибка разбора
        raise HlsError("live_stream", "плейлист без вариантов: эфир не начался или запись недоступна")
    return max(cands, key=lambda v: (v.height, v.bandwidth))


def pick_audio(m: Master, v: Variant) -> AudioMedia | None:
    group = [a for a in m.audio if v.audio_group is None or a.group == v.audio_group] or m.audio
    if not group:
        return None
    return next((a for a in group if a.default), group[0])


# --------------------------------------------------------------------------------------------- план загрузки

@dataclass
class TrackPlan:
    name: str                       # "video" | "audio"
    kind: str                       # "fmp4" | "ts"
    chunks: list[list]              # [url, start|None, end|None]; end включительно
    total: int | None               # суммарный размер, если известен
    duration: float = 0.0


def chunks_of(pl: MediaPlaylist, max_merge: int = 8 * 1024 * 1024) -> tuple[list[list], int | None]:
    """Список запросов в порядке воспроизведения. Смежные диапазоны ОДНОГО И ТОГО ЖЕ URL (включая query) сливаются."""
    items: list[Seg] = ([pl.init] if pl.init else []) + pl.segments
    out: list[list] = []
    total: int | None = 0
    for s in items:
        if s.start is not None and s.length is not None:
            end = s.start + s.length - 1
            if out and out[-1][0] == s.url and out[-1][2] is not None and out[-1][2] + 1 == s.start \
                    and (out[-1][2] - out[-1][1] + 1) + s.length <= max_merge:
                out[-1][2] = end
            else:
                out.append([s.url, s.start, end])
            total = None if total is None else total + s.length
        else:
            out.append([s.url, None, None])
            total = None
    return out, total


def track_kind(pl: MediaPlaylist) -> str:
    first = (pl.init.url if pl.init else pl.segments[0].url).split("?")[0].lower()
    return "ts" if first.endswith((".ts", ".m2ts")) and not pl.init else "fmp4"


FetchText = Callable[[str], Any]   # async (url) -> (status:int, text:str)


@dataclass
class StreamPlan:
    master_url: str
    height: int
    bandwidth: int
    tracks: list[TrackPlan]
    est_size: int
    fingerprint: str
    duration: float

    def to_dict(self) -> dict:
        return asdict(self)


def _status_error(status: int, what: str) -> HlsError:
    if status in (401, 403, 407, 451):
        return HlsError("stream_forbidden", f"{what}: доступ запрещён ({status}) — без обходов")
    if status == 404:
        return HlsError("stream_missing", f"{what}: не найден")
    if status == 429:
        return HlsError("rate_limited", f"{what}: 429")
    if status >= 500:
        return HlsError("retryable", f"{what}: {status}")
    return HlsError("hls_http_error", f"{what}: HTTP {status}")


async def plan_stream(fetch: FetchText, master_url: str, max_height: int | None = None) -> StreamPlan:
    """Предпроверка потока: только текстовые плейлисты. Бросает HlsError с кодом причины."""
    status, text = await fetch(master_url)
    if status != 200:
        raise _status_error(status, "мастер-плейлист")
    master = parse_master(text, master_url)
    if master.protected:
        raise HlsError("protected_stream", "поток зашифрован/защищён DRM")
    if not master.variants:
        if "#EXTINF" not in text:
            # ни вариантов, ни сегментов: так выглядит запись эфира, который не начался или недоступен (проверено на kinescope.io)
            raise HlsError("live_stream", "плейлист пуст: эфир не начался или запись недоступна")
        # допускаем, что по ссылке сразу лежит медиа-плейлист
        variant_uri, variant, audio = master_url, Variant(uri=master_url), None
        media_texts = [("video", master_url, text)]
    else:
        variant = pick_variant(master, max_height)
        audio = pick_audio(master, variant)
        media_texts = []
        for name, uri in (("video", variant.uri), ("audio", audio.uri if audio else None)):
            if not uri:
                continue
            st, tx = await fetch(uri)
            if st != 200:
                raise _status_error(st, f"плейлист {name}")
            media_texts.append((name, uri, tx))
    tracks: list[TrackPlan] = []
    h = hashlib.sha256()
    est = 0
    duration = 0.0
    for name, uri, tx in media_texts:
        pl = parse_media(tx, uri)
        if pl.protected:
            raise HlsError("protected_stream", f"дорожка {name} зашифрована")
        if not pl.endlist:
            raise HlsError("live_stream", "прямой эфир или плейлист без ENDLIST")
        chunks, total = chunks_of(pl)
        if total is None:      # размер файлов неизвестен: оценка по полосе пропускания
            total = int(max(variant.bandwidth, 1) / 8 * pl.total_duration) if name == "video" else int(32000 / 8 * pl.total_duration)
        tracks.append(TrackPlan(name=name, kind=track_kind(pl), chunks=chunks, total=total, duration=pl.total_duration))
        est += total
        duration = max(duration, pl.total_duration)
        h.update(tx.encode("utf-8", "replace"))
    if not tracks:
        raise HlsError("hls_parse_error", "нет дорожек")
    return StreamPlan(master_url=master_url, height=variant.height, bandwidth=variant.bandwidth, tracks=tracks,
                      est_size=est, fingerprint=h.hexdigest(), duration=duration)


# --------------------------------------------------------------------------------------------- склейка

def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


async def mux_tracks(video: Path, audio: Path, out: Path, timeout: float = 600.0, ffmpeg: str | None = None) -> bool:
    """Перепаковка дорожек в один MP4 без перекодирования (`-c copy`). Возвращает False, если ffmpeg недоступен/упал."""
    exe = ffmpeg or ffmpeg_path()
    if not exe:
        return False
    args = [exe, "-nostdin", "-loglevel", "error", "-y", "-i", str(video), "-i", str(audio),
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)]
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (OSError, asyncio.TimeoutError):
        try:
            proc.kill()  # type: ignore[possibly-undefined]
        except Exception:  # noqa: BLE001
            pass
        out.unlink(missing_ok=True)
        return False
    ok = proc.returncode == 0 and out.exists() and out.stat().st_size > 0
    if not ok:
        out.unlink(missing_ok=True)
    return ok
