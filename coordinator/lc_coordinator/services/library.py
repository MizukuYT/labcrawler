"""Библиотека: список скачанных файлов, потоковая отдача для просмотра в браузере и удаление.

Файлы лежат на рабочих серверах. Координатор достаёт их по SSH/SFTP (серверная часть, ключи в браузер не попадают) и отдаёт
браузеру с поддержкой HTTP Range — поэтому видео можно перематывать. Путь файла берётся из базы и проверяется: он обязан
быть внутри каталога хранения сервера и иметь вид {storage_path}/{префикс}/{id}/<файл>.
"""
from __future__ import annotations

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


def list_library(s: Session, *, q: str | None = None, worker: str | None = None, job_id: int | None = None,
                 limit: int = 50, offset: int = 0) -> tuple[list[dict], int, int]:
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
    rows = s.execute(base.order_by(m.FileRec.downloaded_at.desc().nulls_last(), m.FileRec.id.desc())
                     .limit(max(1, min(limit, 500))).offset(offset)).all()
    out = []
    for f, it, md in rows:
        ext = PurePosixPath(f.storage_path).suffix.lstrip(".").lower()
        out.append({
            "file_id": f.id, "id": it.external_id, "job_id": it.job_id, "title": (md.title if md else None) or f"ID {it.external_id}",
            "size": f.size, "server": f.server_name, "downloaded_at": f.downloaded_at, "path": f.storage_path,
            "ext": ext, "playable": ext in PLAYABLE, "duplicate_of": f.dedup_of is not None,
            "replica": f.replica_uri, "source_url": md.source_url if md else None,
        })
    return out, total, int(size)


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
