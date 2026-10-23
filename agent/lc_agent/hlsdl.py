"""Загрузка HLS-потока (политика open_streams): дорожки видео и звука → проверка → склейка → атомарное переименование.

Каждая дорожка пишется в `video.<ext>.track-<имя>.part`; контрольная точка (число готовых запросов, байты, SHA-256
префикса, отпечаток плейлистов) хранится в журнале, поэтому после обрыва/перезапуска докачка идёт с ближайшей границы
запроса, а повреждённый префикс отбрасывается. Никаких обходов: 401/403 на сегменте — окончательная ошибка без повторов,
заголовки не подменяются, шифрованные потоки отсеиваются ещё на этапе плана.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import random
import time
from pathlib import Path
from typing import Callable

import httpx

from lc_agent import hls
from lc_agent.checker import MAX_PLAYLIST, Blocked, CheckCfg, DownloadPlan, _follow, host_allowed
from lc_agent.downloader import (
    GIB, Cancelled, Checkpoint, DiskLow, DownloadError, DownloadResult, _flush_to_disk, _free, _meta_fields, _sha_of, write_metadata,
)
from lc_agent.journal import Journal
from lc_agent.ratelimit import Limiters
from lc_common.paths import item_dir, resolve_inside
from lc_common.retry import classify_status, parse_retry_after, retry_delay
from datetime import datetime, timezone

SEG_MAX_BODY = 64 * 1024 * 1024
CHECKPOINT_BYTES = 4 * 1024 * 1024


def _ck_encode(fp: str, track: str, done: int) -> str:
    return f"{fp}|{track}|{done}"


def _ck_decode(etag: str | None) -> tuple[str, str, int] | None:
    if not etag:
        return None
    parts = etag.split("|")
    if len(parts) != 3 or not parts[2].isdigit():
        return None
    return parts[0], parts[1], int(parts[2])


async def hls_download(plan: DownloadPlan, dest_root: Path, meta: dict, *, client: httpx.AsyncClient, limiters: Limiters,
                       cfg: CheckCfg, min_free_gb: float = 0.0, server: str = "agent",
                       on_progress: Callable[[int, int | None], None] | None = None, cancel: asyncio.Event | None = None,
                       journal: Journal | None = None, free_fn: Callable[[Path], int] = _free, sleep=asyncio.sleep,
                       rng: random.Random | None = None, ffmpeg: str | None = None) -> DownloadResult:
    dest_root = Path(dest_root)
    d = item_dir(dest_root, plan.item_id)
    d.mkdir(parents=True, exist_ok=True)
    tracks = [hls.TrackPlan(**t) for t in (plan.tracks or [])]
    if not tracks:
        raise DownloadError("hls_no_tracks")
    ext = "mp4" if tracks[0].kind == "fmp4" else "ts"
    rel = d.relative_to(dest_root.resolve()).as_posix()
    final = resolve_inside(dest_root, rel, f"video.{ext}")
    fp = plan.fingerprint or ""
    hosts = cfg.download_hosts or cfg.allowed_hosts

    # уже скачано (повторная обработка по at-least-once)
    if final.exists() and (d / "metadata.json").exists():
        sha = (await asyncio.to_thread(_sha_of, final)).hexdigest()       # файл может быть в гигабайты: не в цикле событий, иначе heartbeat молчит минутами
        res = DownloadResult(final, final.stat().st_size, plan.mime, sha, already_present=True)
        write_metadata(dest_root, plan.item_id, _meta_fields(plan, meta, res, server, "completed"))
        if journal:
            journal.remove(plan.item_id)
        return res

    est = plan.size or 0
    reserve = int(min_free_gb * GIB)
    if free_fn(d) < est + reserve:
        raise DiskLow(f"свободно {free_fn(d)} < нужно {est} + резерв {reserve}")
    if journal:
        from dataclasses import asdict
        prev = journal.get(plan.item_id)
        journal.put(plan.item_id, asdict(plan), meta, str(final) + ".part", str(final))
        if prev and prev.etag and prev.etag.startswith(fp + "|"):
            journal.set_checkpoint(plan.item_id, prev.etag, prev.bytes_ok, prev.sha)
    ck_saved = journal.get(plan.item_id) if journal else None

    files: list[tuple[hls.TrackPlan, Path]] = []
    done_total = 0
    resumed = False
    for track in tracks:
        tfinal = resolve_inside(dest_root, rel, f"video.{ext}.track-{track.name}")
        if tfinal.exists():
            files.append((track, tfinal))
            done_total += tfinal.stat().st_size
            continue
        tpart = tfinal.with_name(tfinal.name + ".part")
        start_idx, h, have = 0, hashlib.sha256(), 0
        dec = _ck_decode(ck_saved.etag if ck_saved else None)
        if tpart.exists():
            ok = (dec is not None and dec[0] == fp and dec[1] == track.name and ck_saved.bytes_ok > 0 and ck_saved.sha
                  and tpart.stat().st_size >= ck_saved.bytes_ok)
            if ok:
                prefix = await asyncio.to_thread(_sha_of, tpart, ck_saved.bytes_ok)     # не в цикле событий: иначе heartbeat опаздывает
                if prefix.hexdigest() == ck_saved.sha:
                    with open(tpart, "r+b") as f:
                        f.truncate(ck_saved.bytes_ok)
                    start_idx, h, have, resumed = dec[2], prefix, ck_saved.bytes_ok, True
            if not have:
                tpart.unlink(missing_ok=True)
        await _download_track(track, tpart, start_idx, h, have, fp, plan.item_id, client, limiters, cfg, hosts, reserve,
                              d, cancel, journal, free_fn, sleep, rng, on_progress, done_total, est)
        os.replace(tpart, tfinal)
        files.append((track, tfinal))
        done_total += tfinal.stat().st_size
        if journal:
            journal.clear_checkpoint(plan.item_id)
        ck_saved = None

    info: dict = {"kind": "hls", "height": plan.height, "duration_s": plan.duration, "master_url": plan.url, "tracks": []}
    if len(files) == 1:
        os.replace(files[0][1], final)
        info["tracks"].append({"role": files[0][0].name, "file": final.name})
        info["muxed"] = False
    else:
        vfile = next(p for t, p in files if t.name == "video")
        afile = next(p for t, p in files if t.name == "audio")
        out_part = final.with_name(final.name + ".part")
        if await hls.mux_tracks(vfile, afile, out_part, ffmpeg=ffmpeg):
            os.replace(out_part, final)
            vfile.unlink(missing_ok=True)
            afile.unlink(missing_ok=True)
            info["muxed"] = True
            info["tracks"] = [{"role": "video+audio", "file": final.name}]
        else:
            # ffmpeg недоступен: сохраняем дорожки как есть (видео — основной файл, звук рядом)
            audio_final = resolve_inside(dest_root, rel, "audio.mp4" if ext == "mp4" else "audio.ts")
            os.replace(vfile, final)
            os.replace(afile, audio_final)
            info["muxed"] = False
            a_sha = (await asyncio.to_thread(_sha_of, audio_final)).hexdigest()
            info["tracks"] = [{"role": "video", "file": final.name}, {"role": "audio", "file": audio_final.name, "sha256": a_sha}]
    # контрольная сумма всего файла (сотни МБ) считается в потоке: иначе цикл событий замирает на секунды и heartbeat опаздывает
    sha = (await asyncio.to_thread(_sha_of, final)).hexdigest()
    res = DownloadResult(final, final.stat().st_size, plan.mime, sha, resumed=resumed)
    res.info = info
    write_metadata(dest_root, plan.item_id, _meta_fields(plan, meta, res, server, "completed"))
    if journal:
        journal.remove(plan.item_id)
    return res


async def _fetch_chunk(client, url: str, start: int | None, end: int | None, cfg: CheckCfg, limiters: Limiters, hosts,
                       sleep, rng) -> bytes:
    """Один запрос сегмента с повторами для временных ошибок. 401/403/404 — без повторов и обходов."""
    headers = {}
    if start is not None:
        headers["Range"] = f"bytes={start}-{'' if end is None else end}"
    attempt = 0
    while True:
        attempt += 1
        retry_after = None
        try:
            r, _, body = await _follow(client, "GET", url, cfg, limiters.download, limiters, hosts, headers, SEG_MAX_BODY)
            cls = classify_status(r.status_code)
            if cls == "ok":
                if start is not None:
                    if r.status_code == 206:
                        if end is not None and len(body) != end - start + 1:
                            raise httpx.ReadError("сегмент получен не полностью")
                        return body
                    if start == 0 and (end is None or len(body) == end + 1):
                        return body[: None if end is None else end + 1]
                    raise DownloadError("range_ignored")           # сервер игнорирует Range: гигабайты не читаем
                return body
            if cls == "forbidden":
                raise DownloadError("stream_forbidden")             # без повторов и обходов
            if cls == "not_found":
                raise DownloadError("segment_missing")
            if cls == "fatal":
                raise DownloadError(f"http_{r.status_code}")
            if cls == "rate_limited":
                retry_after = parse_retry_after(r.headers.get("retry-after"), datetime.now(timezone.utc))
                if retry_after is not None:
                    limiters.download.pause_for(retry_after)
        except Blocked as b:
            raise DownloadError(b.code) from None
        except (httpx.HTTPError, ValueError):
            limiters.download.record(None)
        if attempt > cfg.max_retries:
            raise DownloadError("retries_exhausted")
        delay = retry_delay(attempt - 1, cfg.retry_base, cfg.retry_max, rng)
        await sleep(max(delay, retry_after or 0))


async def _download_track(track: hls.TrackPlan, part: Path, start_idx: int, h, have: int, fp: str, item_id: int, client,
                          limiters, cfg, hosts, reserve: int, d: Path, cancel, journal, free_fn, sleep, rng, on_progress,
                          done_before: int, est: int) -> None:
    size = have
    since_ck = 0
    last_idx = start_idx
    with open(part, "ab" if have else "wb") as f:
        try:
            for idx in range(start_idx, len(track.chunks)):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                url, start, end = track.chunks[idx]
                if not host_allowed(url, hosts):
                    raise DownloadError("download_host_blocked")
                if free_fn(d) < reserve:
                    raise DiskLow("свободное место опустилось ниже резерва")
                body = await _fetch_chunk(client, url, start, end, cfg, limiters, hosts, sleep, rng)
                await limiters.bandwidth.throttle(len(body))
                f.write(body)
                h.update(body)
                size += len(body)
                since_ck += len(body)
                last_idx = idx + 1
                if on_progress:
                    on_progress(done_before + size, est or None)
                if since_ck >= CHECKPOINT_BYTES or last_idx == len(track.chunks):
                    since_ck = 0
                    await asyncio.to_thread(_flush_to_disk, f)         # принудительная запись на диск — в потоке
                    if journal:
                        journal.set_checkpoint(item_id, _ck_encode(fp, track.name, last_idx), size, h.hexdigest())
                await asyncio.sleep(0)
        finally:
            f.flush()
            os.fsync(f.fileno())
            if journal and last_idx > start_idx and last_idx < len(track.chunks):
                # точка последнего сохранённого запроса (при исключении — то, что реально записано)
                journal.set_checkpoint(item_id, _ck_encode(fp, track.name, last_idx), size, h.hexdigest())
    if track.total is not None and track.chunks and all(c[1] is not None for c in track.chunks):
        if size != track.total:
            part.unlink(missing_ok=True)
            raise DownloadError("size_mismatch")
