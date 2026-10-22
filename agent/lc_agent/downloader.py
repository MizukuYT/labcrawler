"""Загрузка файлов (раздел 8): .part -> проверка размера и SHA-256 -> атомарное переименование.

Структура: {storage_path}/{id-prefix}/{id}/metadata.json и video.{ext}; название — только в metadata.json.

Докачка по HTTP Range разрешена только для проверенного префикса временного файла: совпадение ETag,
размера и SHA-256 префикса с контрольной точкой (в памяти на время вызова и в журнале — между перезапусками).
Иначе временный файл удаляется и загрузка начинается заново (раздел 8, 13: «повреждение временного файла»).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from lc_agent.checker import CheckCfg, DownloadPlan
from lc_agent.journal import Journal
from lc_agent.ratelimit import Limiters
from lc_common.paths import item_dir, resolve_inside, safe_extension
from lc_common.retry import classify_status, parse_retry_after, retry_delay

GIB = 1024 ** 3
CHUNK = 64 * 1024
CHECKPOINT_EVERY = 8 * 1024 * 1024


class DiskLow(Exception):
    """Недостаточно места (с учётом резерва min_free_space_gb)."""


class Cancelled(Exception):
    """Загрузка остановлена по команде; .part сохранён для продолжения."""


class DownloadError(Exception):
    def __init__(self, code: str, retryable: bool = False, retry_after: float | None = None):
        super().__init__(code)
        self.code, self.retryable, self.retry_after = code, retryable, retry_after


@dataclass
class Checkpoint:
    etag: str | None = None
    bytes_ok: int = 0
    sha: str | None = None


@dataclass
class DownloadResult:
    path: Path
    size: int
    mime: str
    sha256: str
    resumed: bool = False
    already_present: bool = False
    attempts: int = 1
    info: dict = field(default_factory=dict)     # сведения о HLS (дорожки, склейка)


def _flush_to_disk(f) -> None:
    """flush + fsync: на медленном диске занимает секунды, поэтому вызывается из потока, а не из цикла событий."""
    f.flush()
    os.fsync(f.fileno())


def _free(path: Path) -> int:
    return shutil.disk_usage(path).free


def write_json_atomic(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def remove_item_dir(dest_root: Path, item_id: int) -> int:
    """Удалить каталог материала целиком (дубль). Возвращает число удалённых файлов; путь проверяется."""
    d = item_dir(Path(dest_root), item_id)
    if not d.exists():
        return 0
    n = sum(1 for p in d.rglob("*") if p.is_file())
    shutil.rmtree(d)
    return n


def write_metadata(dest_root: Path, item_id: int, fields: dict) -> Path:
    """metadata.json (UTF-8, атомарно); нужен и для найденных, но не скачанных материалов."""
    d = item_dir(dest_root, item_id)
    d.mkdir(parents=True, exist_ok=True)
    p = resolve_inside(dest_root, d.relative_to(Path(dest_root).resolve()).as_posix(), "metadata.json")
    write_json_atomic(p, {"id": item_id, **fields})
    return p


def _meta_fields(plan: DownloadPlan, meta: dict, res: DownloadResult, server: str, status: str) -> dict:
    return {
        "title": plan.title, "source_url": meta.get("source_url"), "download_url": plan.url,
        "discovered_at": meta.get("discovered_at"),
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "size": res.size, "mime": res.mime, "checksum": {"algorithm": "sha256", "value": res.sha256},
        "server": server, "local_path": str(res.path), "status": status,
        **({"job_id": meta["job_id"]} if meta.get("job_id") is not None else {}),     # для сверки с координатором
        **({"extra": meta["extra"]} if meta.get("extra") else {}),
        **({"hls": res.info} if res.info else {}),
    }


def _sha_of(path: Path, upto: int | None = None):
    h = hashlib.sha256()
    left = upto
    with open(path, "rb") as f:
        while True:
            n = CHUNK if left is None else min(CHUNK, left)
            if n == 0:
                break
            b = f.read(n)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h


async def download(plan: DownloadPlan, dest_root: Path, meta: dict, *, client: httpx.AsyncClient, limiters: Limiters,
                   cfg: CheckCfg, min_free_gb: float = 0.0, server: str = "agent",
                   on_progress: Callable[[int, int | None], None] | None = None,
                   cancel: asyncio.Event | None = None, journal: Journal | None = None,
                   free_fn: Callable[[Path], int] = _free, sleep=asyncio.sleep,
                   rng: random.Random | None = None) -> DownloadResult:
    """Скачать файл с повторными попытками. Исключения: DiskLow, Cancelled, DownloadError(фатальная)."""
    if plan.kind == "hls":
        from lc_agent.hlsdl import hls_download

        return await hls_download(plan, dest_root, meta, client=client, limiters=limiters, cfg=cfg, min_free_gb=min_free_gb,
                                  server=server, on_progress=on_progress, cancel=cancel, journal=journal,
                                  free_fn=free_fn, sleep=sleep, rng=rng)
    dest_root = Path(dest_root)
    d = item_dir(dest_root, plan.item_id)
    d.mkdir(parents=True, exist_ok=True)
    ext = safe_extension(plan.mime)
    final = resolve_inside(dest_root, d.relative_to(dest_root.resolve()).as_posix(), f"video.{ext}")
    part = final.with_name(final.name + ".part")

    # уже скачано ранее (повторная обработка по at-least-once): ничего не делаем
    if final.exists() and (plan.size is None or final.stat().st_size == plan.size):
        sha = (await asyncio.to_thread(_sha_of, final)).hexdigest()
        res = DownloadResult(final, final.stat().st_size, plan.mime, sha, already_present=True)
        write_metadata(dest_root, plan.item_id, _meta_fields(plan, meta, res, server, "completed"))
        if journal:
            journal.remove(plan.item_id)
        return res

    ck = Checkpoint()
    if journal:
        prev = journal.get(plan.item_id)
        journal.put(plan.item_id, asdict(plan), meta, str(part), str(final))
        if prev and prev.etag is not None and prev.etag == plan.etag and prev.bytes_ok > 0 and prev.sha:
            ck = Checkpoint(prev.etag, prev.bytes_ok, prev.sha)
            journal.set_checkpoint(plan.item_id, ck.etag, ck.bytes_ok, ck.sha)
    attempt = 0
    while True:
        attempt += 1
        try:
            res = await _attempt(plan, d, part, final, client, limiters, cfg, min_free_gb, on_progress, cancel,
                                 free_fn, ck, journal)
            res.attempts = attempt
            write_metadata(dest_root, plan.item_id, _meta_fields(plan, meta, res, server, "completed"))
            if journal:
                journal.remove(plan.item_id)
            return res
        except (Cancelled, DiskLow):
            if journal:
                journal.set_status(plan.item_id, "paused")
            raise
        except DownloadError as e:
            if not e.retryable or attempt > cfg.max_retries:
                if journal:
                    journal.remove(plan.item_id)
                raise
            delay = retry_delay(attempt - 1, cfg.retry_base, cfg.retry_max, rng)
            if e.retry_after is not None:
                delay = max(delay, e.retry_after)
            await sleep(delay)
        except httpx.HTTPError:
            if attempt > cfg.max_retries:
                if journal:
                    journal.remove(plan.item_id)
                raise DownloadError("network_error") from None
            await sleep(retry_delay(attempt - 1, cfg.retry_base, cfg.retry_max, rng))


async def _attempt(plan: DownloadPlan, d: Path, part: Path, final: Path, client, limiters: Limiters, cfg: CheckCfg,
                   min_free_gb: float, on_progress, cancel, free_fn, ck: Checkpoint,
                   journal: Journal | None) -> DownloadResult:
    reserve = int(min_free_gb * GIB)
    have = 0
    h = hashlib.sha256()
    if part.exists():
        usable = (ck.bytes_ok > 0 and ck.etag is not None and ck.etag == plan.etag and plan.accept_ranges
                  and part.stat().st_size >= ck.bytes_ok and (plan.size is None or ck.bytes_ok < plan.size))
        if usable:
            prefix = await asyncio.to_thread(_sha_of, part, ck.bytes_ok)
            if prefix.hexdigest() == ck.sha:
                with open(part, "r+b") as f:
                    f.truncate(ck.bytes_ok)          # отбрасываем непроверенный «хвост»
                have, h = ck.bytes_ok, prefix
        if not have:
            part.unlink(missing_ok=True)
            ck.etag, ck.bytes_ok, ck.sha = None, 0, None
            if journal:
                journal.clear_checkpoint(plan.item_id)
    need = (plan.size - have) if plan.size is not None else 0
    if free_fn(d) < need + reserve:
        raise DiskLow(f"свободно {free_fn(d)} < нужно {need} + резерв {reserve}")

    def save_ck(size_now: int) -> None:
        ck.etag, ck.bytes_ok, ck.sha = plan.etag, size_now, h.hexdigest()
        if journal:
            journal.set_checkpoint(plan.item_id, ck.etag, ck.bytes_ok, ck.sha)

    headers = {"User-Agent": cfg.user_agent}
    if have:
        headers["Range"] = f"bytes={have}-"
        headers["If-Range"] = plan.etag or ""
    await limiters.download.acquire()
    async with limiters.conns:
        async with client.stream("GET", plan.url, headers=headers, timeout=cfg.timeout, follow_redirects=False) as r:
            limiters.download.record(r.status_code)
            code = r.status_code
            cls = classify_status(code)
            if code == 416:  # диапазон вне файла: временный файл бесполезен
                part.unlink(missing_ok=True)
                ck.etag, ck.bytes_ok, ck.sha = None, 0, None
                raise DownloadError("range_not_satisfiable", retryable=True)
            if cls == "rate_limited":
                ra = parse_retry_after(r.headers.get("retry-after"), datetime.now(timezone.utc))
                if ra is not None:
                    limiters.download.pause_for(ra)
                raise DownloadError("rate_limited", retryable=True, retry_after=ra)
            if cls == "retryable":
                raise DownloadError(f"http_{code}", retryable=True)
            if cls != "ok":
                raise DownloadError(f"http_{code}")      # 401/403/404/…: без обходов и повторов
            mode, resumed = "ab", False
            if have:
                if code == 206:
                    if not r.headers.get("content-range", "").startswith(f"bytes {have}-"):
                        raise DownloadError("bad_content_range", retryable=True)
                    resumed = True
                else:  # сервер проигнорировал Range или ETag изменился: начинаем с нуля
                    mode, have, h = "wb", 0, hashlib.sha256()
            total = plan.size
            cl = r.headers.get("content-length")
            if total is None and cl and cl.isdigit():
                total = int(cl) + have
            done, since_ck = have, 0
            try:
                with open(part, mode) as f:
                    try:
                        async for chunk in r.aiter_bytes(CHUNK):
                            if cancel is not None and cancel.is_set():
                                raise Cancelled()
                            await limiters.bandwidth.throttle(len(chunk))
                            f.write(chunk)
                            h.update(chunk)
                            done += len(chunk)
                            since_ck += len(chunk)
                            if on_progress:
                                on_progress(done, total)
                            if since_ck >= CHECKPOINT_EVERY:
                                since_ck = 0
                                await asyncio.to_thread(_flush_to_disk, f)         # принудительная запись на диск — в потоке
                                save_ck(done)               # периодический чекпоинт: переживает kill -9
                                if free_fn(d) < reserve:
                                    raise DiskLow("свободное место опустилось ниже резерва")
                            await asyncio.sleep(0)
                    finally:
                        # при любом выходе (обрыв, отмена, нехватка места) записанное нами достоверно
                        f.flush()
                        os.fsync(f.fileno())
                        save_ck(done)
            except OSError as e:
                if getattr(e, "errno", None) == 28:  # ENOSPC
                    raise DiskLow("диск заполнен") from None
                raise
    size = part.stat().st_size
    if total is not None and size < total:
        raise DownloadError("truncated", retryable=True)           # .part сохраняется для докачки
    if total is not None and size > total:
        part.unlink(missing_ok=True)                                # повреждение: начать заново
        ck.etag, ck.bytes_ok, ck.sha = None, 0, None
        raise DownloadError("size_mismatch", retryable=True)
    os.replace(part, final)
    ck.etag, ck.bytes_ok, ck.sha = None, 0, None
    return DownloadResult(final, size, plan.mime, h.hexdigest(), resumed=resumed)
