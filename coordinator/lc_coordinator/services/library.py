"""Библиотека: список скачанных файлов, потоковая отдача для просмотра в браузере и удаление.

Файлы лежат на рабочих серверах. Координатор достаёт их по SSH/SFTP (серверная часть, ключи в браузер не попадают) и отдаёт
браузеру с поддержкой HTTP Range — поэтому видео можно перематывать. Путь файла берётся из базы и проверяется: он обязан
быть внутри каталога хранения сервера и иметь вид {storage_path}/{префикс}/{id}/<файл>.
"""
from __future__ import annotations

import difflib
import re
import shlex
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.paths import id_prefix
from lc_coordinator import models as m
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.jobs import JobError, NotFound

CHUNK = 256 * 1024
PLAYABLE = {"mp4": "video/mp4", "webm": "video/webm", "mov": "video/mp4", "mkv": "video/x-matroska"}   # что умеет браузер: mp4/webm


class LibraryError(JobError):
    status = 502


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


SORTS = {"new": "сначала новые", "old": "сначала старые", "title": "по названию", "size": "по размеру", "id": "по ID"}


def _order(sort: str | None):
    if sort == "old":
        return (m.FileRec.downloaded_at.asc().nulls_last(), m.FileRec.id.asc())
    if sort == "title":
        return (func.lower(func.coalesce(m.MediaMetadata.title, "")).asc(), m.Item.external_id.asc())
    if sort == "size":
        return (m.FileRec.size.desc().nulls_last(), m.FileRec.id.desc())
    if sort == "id":
        return (m.Item.external_id.asc(), m.FileRec.id.asc())
    return (m.FileRec.downloaded_at.desc().nulls_last(), m.FileRec.id.desc())


def _duration(md) -> float | None:
    v = (md.extra or {}).get("duration_s") if md is not None and isinstance(md.extra, dict) else None
    return float(v) if isinstance(v, (int, float)) and v > 0 else None


def list_library(s: Session, *, q: str | None = None, worker: str | None = None, job_id: int | None = None,
                 limit: int = 50, offset: int = 0, sort: str | None = None) -> tuple[list[dict], int, int]:
    """Скачанные и не удалённые файлы: (строки, всего, суммарный размер). По одному файлу на материал — последний."""
    cond = [m.FileRec.deleted_at.is_(None)]
    if worker:
        cond.append(m.FileRec.server_name == worker)
    if job_id is not None:
        cond.append(m.Item.job_id == job_id)
    if q:
        q = q.strip()
        if q.isdigit():
            cond.append(m.Item.external_id == int(q))
        else:
            cond.append(m.MediaMetadata.title.ilike(_like(q), escape="\\"))
    base = (select(m.FileRec, m.Item, m.MediaMetadata)
            .join(m.Download, m.Download.id == m.FileRec.download_id)
            .join(m.Item, m.Item.id == m.Download.item_id)
            .outerjoin(m.MediaMetadata, m.MediaMetadata.item_id == m.Item.id)
            .where(*cond))
    total = s.scalar(select(func.count()).select_from(base.with_only_columns(m.FileRec.id).subquery())) or 0
    sq = base.with_only_columns(m.FileRec.id, m.FileRec.size).subquery()
    size = s.scalar(select(func.coalesce(func.sum(sq.c.size), 0))) or 0          # сумма по подзапросу, а не по таблице (иначе размер умножится на число файлов)
    rows = s.execute(base.order_by(*_order(sort)).limit(max(1, min(limit, 500))).offset(offset)).all()
    out = []
    for f, it, md in rows:
        ext = PurePosixPath(f.storage_path).suffix.lstrip(".").lower()
        out.append({
            "file_id": f.id, "id": it.external_id, "job_id": it.job_id, "title": (md.title if md else None) or f"ID {it.external_id}",
            "size": f.size, "server": f.server_name, "downloaded_at": f.downloaded_at, "path": f.storage_path,
            "ext": ext, "playable": ext in PLAYABLE, "duplicate_of": f.dedup_of is not None,
            "replica": f.replica_uri, "source_url": md.source_url if md else None, "duration": _duration(md),
        })
    return out, total, int(size)


def server_counts(s: Session, limit: int = 4) -> list[tuple[str, int]]:
    """Серверы с наибольшим числом файлов в библиотеке (для полок «Сервер …»)."""
    rows = s.execute(select(m.FileRec.server_name, func.count()).where(m.FileRec.deleted_at.is_(None), m.FileRec.server_name.is_not(None))
                     .group_by(m.FileRec.server_name).order_by(func.count().desc(), m.FileRec.server_name).limit(limit)).all()
    return [(n, int(c)) for n, c in rows]


def suggestions(s: Session, limit: int = 300) -> list[str]:
    """Подсказки для поля поиска: названия и ID скачанных материалов, новые первыми (формируются из самой библиотеки)."""
    rows = s.execute(select(m.MediaMetadata.title, m.Item.external_id)
                     .select_from(m.FileRec).join(m.Download, m.Download.id == m.FileRec.download_id)
                     .join(m.Item, m.Item.id == m.Download.item_id)
                     .outerjoin(m.MediaMetadata, m.MediaMetadata.item_id == m.Item.id)
                     .where(m.FileRec.deleted_at.is_(None))
                     .order_by(m.FileRec.downloaded_at.desc().nulls_last(), m.FileRec.id.desc()).limit(limit * 2)).all()
    out: list[str] = []
    seen: set[str] = set()
    for title, ext in rows:
        for v in ((title or "").strip()[:120], str(ext)):
            if v and v not in seen:
                seen.add(v)
                out.append(v)
    return out[:limit]


def did_you_mean(q: str, pool: list[str], n: int = 5) -> list[str]:
    """Что пользователь, вероятно, искал: близкие по написанию названия и названия, где встречается начало слова запроса."""
    ql = q.strip().lower()
    if not ql:
        return []
    low = {v.lower(): v for v in pool}
    found = [low[k] for k in difflib.get_close_matches(ql, list(low), n=n, cutoff=0.5)]
    stem = ql[:3]
    if len(stem) >= 3:
        found += [v for k, v in low.items() if any(w.startswith(stem) for w in re.split(r"\W+", k)) and v not in found]
    return found[:n]


THUMB_NAME = "thumb.jpg"
THUMB_MAX = 2 * 1024 * 1024


def placeholder_svg(ext_id: int) -> bytes:
    """Картинка-заглушка вместо кадра (если на сервере нет ffmpeg или он не ответил): цвет зависит от ID, как у обложек."""
    h1 = (int(ext_id) * 47) % 360
    h2 = (h1 + 45) % 360
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
            f'<stop offset="0" stop-color="hsl({h1} 55% 40%)"/><stop offset="1" stop-color="hsl({h2} 60% 20%)"/></linearGradient></defs>'
            f'<rect width="320" height="180" fill="url(#g)"/><circle cx="160" cy="88" r="30" fill="#fff" fill-opacity=".2"/>'
            f'<path d="M150 70v36l32-18z" fill="#fff" fill-opacity=".92"/>'
            f'<text x="12" y="168" fill="#fff" fill-opacity=".8" font-family="sans-serif" font-size="13">ID {int(ext_id)}</text></svg>').encode()


async def _read_small(sftp, path: str) -> bytes | None:
    import asyncssh

    try:
        size = (await sftp.stat(path)).size or 0
        if not 0 < size <= THUMB_MAX:
            return None
        f = await sftp.open(path, "rb")
    except (asyncssh.SFTPError, OSError):
        return None
    try:
        data = await f.read(THUMB_MAX + 1, 0)
    finally:
        await f.close()
    return bytes(data) if data and len(data) <= THUMB_MAX else None


def _thumb_command(video: PurePosixPath, thumb: PurePosixPath, at: float) -> str:
    part = shlex.quote(str(thumb) + ".part")

    def one(t: float) -> str:
        return (f"timeout 25 nice -n 10 ffmpeg -nostdin -v error -y -ss {t:.1f} -i {shlex.quote(str(video))} -frames:v 1 "
                f"-vf scale=480:-2 -q:v 5 -update 1 -f image2 {part}")

    pick = one(at) if at <= 0 else f"{one(at)} || {one(0)}"
    return f"command -v ffmpeg >/dev/null 2>&1 && ( {pick} ) && mv -f {part} {shlex.quote(str(thumb))}"


async def load_thumb(connector, w: m.Worker, folder: PurePosixPath, video: PurePosixPath, duration: float | None) -> bytes | None:
    """JPEG-кадр материала. Кадр хранится на самом сервере рядом с видео (общий для обоих координаторов, переживает перезапуск):
    есть — отдаём, нет — один раз делаем ffmpeg-ом на сервере (если он там есть). None — кадра получить не удалось."""
    thumb = folder / THUMB_NAME
    conn = await _connect(connector, w)
    try:
        async with conn.start_sftp_client() as sftp:
            data = await _read_small(sftp, str(thumb))
        if data is not None:
            return data
        at = min(3.0, duration * 0.15) if duration else 1.0
        r = await conn.run(_thumb_command(video, thumb, at), check=False)
        if getattr(r, "exit_status", 1) != 0:
            return None
        async with conn.start_sftp_client() as sftp:
            return await _read_small(sftp, str(thumb))
    finally:
        conn.close()


def get_file(s: Session, file_id: int) -> tuple[m.FileRec, m.Worker, int]:
    """Файл библиотеки, сервер, на котором он лежит, и внешний ID материала."""
    row = s.execute(select(m.FileRec, m.Item.external_id).join(m.Download, m.Download.id == m.FileRec.download_id)
                    .join(m.Item, m.Item.id == m.Download.item_id).where(m.FileRec.id == file_id)).first()
    if row is None or row[0].deleted_at is not None:
        raise NotFound("файл не найден (возможно, уже удалён)")
    f, ext_id = row
    w = s.scalars(select(m.Worker).where(m.Worker.name == f.server_name)).first()
    if w is None:
        raise NotFound("сервер, на котором лежит файл, не найден")
    return f, w, ext_id


def safe_paths(f: m.FileRec, w: m.Worker, ext_id: int) -> tuple[PurePosixPath, PurePosixPath]:
    """(каталог материала, файл). Путь из базы не принимается на веру: только {storage}/{префикс}/{id}/<имя без вложенности>."""
    root = PurePosixPath(w.storage_path or "/")
    p = PurePosixPath(f.storage_path)
    expected = root / id_prefix(ext_id) / str(ext_id)
    if ".." in p.parts or p.parent != expected or not re.fullmatch(r"[\w.\-]{1,64}", p.name) or str(root) in ("/", "."):
        raise LibraryError("путь файла вне каталога хранения сервера — действие отклонено")
    return expected, p


def audio_sibling(path: PurePosixPath) -> PurePosixPath:
    """Звук, сохранённый рядом с видео, если ffmpeg на сервере не склеил дорожки."""
    return path.with_name("audio" + path.suffix)


def _target(w: m.Worker):
    from lc_coordinator.ssh.gateway import SshTarget

    return SshTarget(host=w.host, port=w.ssh_port, user=w.ssh_user or "",
                     key_ref=w.ssh_key_ref if w.auth_method == "key" else None,
                     password_ref=w.ssh_key_ref if w.auth_method == "password_ref" else None, name=w.name)


async def _connect(connector, w: m.Worker):
    from lc_coordinator.ssh.gateway import GatewayError

    try:
        return await connector.connect(_target(w))
    except GatewayError as e:
        raise LibraryError(f"сервер {w.name} недоступен ({e}) — файл лежит на нём; включите сервер и повторите") from None


async def file_info(connector, w: m.Worker, path: PurePosixPath) -> dict:
    """Размер видеофайла на сервере и наличие отдельной звуковой дорожки (одним SSH-подключением)."""
    import asyncssh

    conn = await _connect(connector, w)
    try:
        async with conn.start_sftp_client() as sftp:
            try:
                size = (await sftp.stat(str(path))).size
            except (asyncssh.SFTPError, OSError):
                raise LibraryError(f"файла нет на сервере {w.name} (удалён вручную?)") from None
            audio = None
            try:
                a = audio_sibling(path)
                audio = {"size": (await sftp.stat(str(a))).size}
            except (asyncssh.SFTPError, OSError):
                pass
    finally:
        conn.close()
    return {"size": size, "audio": audio}


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Range: bytes=a-b | a- | -n  ->  (start, end включительно); None — заголовка нет; ValueError — недопустимый."""
    if not header:
        return None
    mo = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not mo or (mo.group(1) == "" and mo.group(2) == ""):
        raise ValueError("bad range")
    a, b = mo.groups()
    if a == "":
        n = int(b)
        if n == 0:
            raise ValueError("bad range")
        return max(0, size - n), size - 1
    start = int(a)
    end = int(b) if b else size - 1
    if start >= size or end < start:
        raise ValueError("unsatisfiable")
    return start, min(end, size - 1)


class RemoteFile:
    """Открытый на сервере файл: размер известен заранее (ошибки подключения и «файла нет» — до начала ответа браузеру)."""

    def __init__(self, stack: AsyncExitStack, f, size: int):
        self._stack, self._f, self.size = stack, f, size

    @classmethod
    async def open(cls, connector, w: m.Worker, path: PurePosixPath) -> "RemoteFile":
        import asyncssh

        stack = AsyncExitStack()
        try:
            conn = await _connect(connector, w)
            stack.callback(conn.close)
            sftp = await stack.enter_async_context(conn.start_sftp_client())
            try:
                size = (await sftp.stat(str(path))).size
                f = await sftp.open(str(path), "rb")
            except (asyncssh.SFTPError, OSError):
                raise LibraryError(f"файла нет на сервере {w.name} (удалён вручную?)") from None
            stack.push_async_callback(f.close)
            return cls(stack, f, size or 0)
        except BaseException:
            await stack.aclose()
            raise

    async def iter_range(self, start: int, end: int) -> AsyncIterator[bytes]:
        pos = start
        while pos <= end:
            data = await self._f.read(min(CHUNK, end - pos + 1), pos)
            if not data:
                break
            pos += len(data)
            yield data

    async def close(self) -> None:
        await self._stack.aclose()


async def delete_file(s: Session, connector, f: m.FileRec, w: m.Worker, ext_id: int, user, ip: str | None) -> dict[str, Any]:
    """Удаляет каталог материала на сервере (видео, звук, metadata.json) и скрывает файл в библиотеке.

    Запись в базе остаётся (deleted_at): материал по-прежнему «загружен» для статистики задания и не скачивается повторно."""
    folder, _ = safe_paths(f, w, ext_id)
    conn = await _connect(connector, w)
    try:
        r = await conn.run(f"rm -rf -- {shlex.quote(str(folder))}", check=False)
    finally:
        conn.close()
    if getattr(r, "exit_status", 1) != 0:
        raise LibraryError(f"не удалось удалить файлы на сервере {w.name}")
    now = datetime.now(timezone.utc)
    siblings = s.scalars(select(m.FileRec).join(m.Download, m.Download.id == m.FileRec.download_id)
                         .join(m.Item, m.Item.id == m.Download.item_id)
                         .where(m.Item.external_id == ext_id, m.FileRec.server_name == w.name,
                                m.FileRec.deleted_at.is_(None))).all()
    for x in siblings:
        x.deleted_at = now
    audit(s, user=user, action="library.delete", target_type="file", target_id=str(f.id), ip=ip,
          details={"item": ext_id, "server": w.name, "size": f.size})
    emit_event(s, op="library.delete", worker_id=w.id, item_id=ext_id, result="deleted",
               message=f"ID {ext_id}: файлы удалены с сервера {w.name} из библиотеки")
    return {"item": ext_id, "server": w.name, "size": f.size or 0}
