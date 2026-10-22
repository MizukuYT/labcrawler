"""Идемпотентное сохранение результатов агента (разделы 7, 8, 13, критерий 5).

Повторная отправка того же батча (at-least-once) не создаёт дубликатов: items/media_metadata/downloads/files
защищены уникальными ключами, статус не откатывается (merge_status), контрольная точка и результаты
записываются в одной транзакции.

Запись пакетная: результаты батча сначала сворачиваются по ID в памяти, затем выполняется фиксированное число
SQL-запросов на батч (а не по запросу на элемент) — это основа производительности координатора.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from lc_common.paths import is_inside_pure
from lc_common.schemas import ItemResult, ProgressReq, ReconcileReq, ReplicasReq
from lc_common.states import ItemStatus, merge_status
from lc_coordinator import models as m
from lc_coordinator.services import leasing
from lc_coordinator.services.audit import emit_event

VALID_STATUSES = {e.value for e in ItemStatus}
META_FIELDS = ("title", "download_url", "mime", "size", "discovered_at", "extra")


@dataclass
class Folded:
    """Результат нескольких сообщений об одном ID, свёрнутый в одно итоговое состояние."""
    status: ItemStatus | None = None
    attempts: int = 0
    reason_code: str | None = None
    http_status: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    download: ItemResult | None = None          # последнее сообщение о загрузке (downloading/completed)
    source_url: str | None = None
    wants_download: bool = False


def save_progress(s: Session, w: m.Worker, req: ProgressReq) -> dict:
    # 1. fencing + контрольная точка: устаревший агент отклоняется целиком (StaleLease -> 409)
    ch = leasing.checkpoint(s, req.chunk_id, w.id, req.attempt, req.next_id)
    saved, duplicates, dedup = save_items(s, w, ch, req.items)
    # duplicates: ID, уже загруженные другим сервером; агент удаляет свою лишнюю копию
    # dedup: файлы с той же SHA-256, что и у ранее сохранённых на другом сервере (режим dedup=reference)
    return {"saved": saved, "next_id": ch.next_id, "lease_expires_at": ch.lease_expires_at, "duplicates": duplicates,
            "dedup": dedup}


def _validate(s: Session, w: m.Worker, ch: m.RangeChunk, items: list[ItemResult]) -> None:
    for it in items:
        if it.status not in VALID_STATUSES:
            raise HTTPException(422, f"неизвестный статус {it.status!r}")
        if not (ch.range_start <= it.external_id <= ch.range_end):
            raise HTTPException(422, f"ID {it.external_id} вне блока [{ch.range_start}, {ch.range_end}]")
        if it.local_path and not is_inside_pure(w.storage_path, it.local_path):
            emit_event(s, level="ERROR", op="path_rejected", worker_id=w.id, job_id=ch.job_id, chunk_id=ch.id,
                       item_id=it.external_id, error_code="path_outside_storage", result="rejected",
                       message="путь файла вне каталога хранения сервера")
            s.commit()  # событие безопасности сохраняем, даже когда батч отклонён
            raise HTTPException(422, "local_path вне каталога хранения")


def _fold(items: list[ItemResult], existing_status: dict[int, str | None]) -> dict[int, Folded]:
    out: dict[int, Folded] = {}
    for r in items:
        f = out.setdefault(r.external_id, Folded())
        old = f.status if f.status is not None else (ItemStatus(existing_status[r.external_id])
                                                     if existing_status.get(r.external_id) not in (None, "pending") else None)
        f.status = merge_status(old, ItemStatus(r.status))
        f.attempts = max(f.attempts, r.attempts or 0)
        if ItemStatus(r.status) == f.status:           # причина и HTTP-статус — от сообщения с итоговым статусом
            f.reason_code, f.http_status = r.reason_code, r.http_status if r.http_status is not None else f.http_status
        for k in META_FIELDS:
            v = getattr(r, k)
            if v is not None:
                f.meta[k] = v
        if r.source_url:
            f.source_url = r.source_url
        if r.status in ("downloading", "completed", "download_queued") or r.local_path:
            f.wants_download = True
            if f.download is None or r.status == "completed" or f.download.status != "completed":
                f.download = r
    return out


def save_items(s: Session, w: m.Worker, ch: m.RangeChunk,
               items: list[ItemResult]) -> tuple[int, list[int], list[dict]]:
    if not items:
        return 0, [], []
    _validate(s, w, ch, items)
    ids = sorted({i.external_id for i in items})
    rows = {i.external_id: i for i in s.scalars(
        select(m.Item).where(m.Item.job_id == ch.job_id, m.Item.external_id.in_(ids)).with_for_update())}
    missing = [i for i in ids if i not in rows]
    if missing:
        s.execute(pg_insert(m.Item).values(
            [{"job_id": ch.job_id, "external_id": i, "status": "pending", "attempts": 0} for i in missing]
        ).on_conflict_do_nothing(constraint="uq_items_job_external"))
        s.flush()
        for i in s.scalars(select(m.Item).where(m.Item.job_id == ch.job_id, m.Item.external_id.in_(missing))
                           .with_for_update()):
            rows[i.external_id] = i

    folded = _fold(items, {i: (rows[i].status if rows[i].status != "pending" else None) for i in ids})
    updates: list[dict] = []
    duplicates: list[int] = []
    meta_rows: list[dict] = []
    dl_rows: list[dict] = []
    for ext, f in folded.items():
        it = rows[ext]
        # тот же ID уже загружен другим сервером (повторная выдача блока): повтор игнорируется
        if it.status == "completed" and it.worker_id not in (None, w.id) and f.wants_download:
            emit_event(s, level="WARNING", op="duplicate_download", worker_id=w.id, job_id=ch.job_id, chunk_id=ch.id,
                       item_id=ext, result="ignored", message=f"ID {ext} уже загружен другим сервером; повтор игнорируется")
            duplicates.append(ext)
            continue
        new_status = f.status if f.status is not None else ItemStatus(it.status)
        changed = new_status.value != it.status
        updates.append({
            "id": it.id, "status": new_status.value, "attempts": max(it.attempts or 0, f.attempts),
            "reason_code": f.reason_code if (changed or f.reason_code) else it.reason_code,
            "http_status": f.http_status if (f.http_status is not None and (changed or it.http_status is None)) else it.http_status,
            "chunk_id": ch.id, "worker_id": w.id,
        })
        if new_status == ItemStatus.completed and f.status != ItemStatus.completed:
            continue  # запоздалое сообщение после «completed»: метаданные и файл уже сохранены
        if f.meta:
            meta_rows.append({"item_id": it.id, "source_url": f.source_url, **{k: f.meta.get(k) for k in META_FIELDS}})
        if f.wants_download and f.download is not None:
            dl_rows.append(_download_row(w, it, f.download))
    if updates:
        s.execute(update(m.Item), updates)
    if meta_rows:
        _upsert_metadata(s, meta_rows)
    dedup: list[dict] = []
    if dl_rows:
        cands = [(r["item_id"], r["checksum"], r["bytes_total"]) for r in dl_rows
                 if r.get("_file") and r.get("checksum")]
        _upsert_downloads(s, w, dl_rows)
        if cands:
            dedup = link_duplicates(s, w, ch.job_id, cands)
    s.flush()
    return len(items), duplicates, dedup


def link_duplicates(s: Session, w: m.Worker, job_id: int, cands: list[tuple[int, str, int | None]]) -> list[dict]:
    """Дедупликация по SHA-256 (раздел 24): файл с той же суммой и размером, что у более раннего файла задания,
    помечается дубликатом (`files.dedup_of`). Возвращает дубликаты, чей оригинал лежит на ДРУГОМ сервере."""
    sums = {c for _, c, _ in cands}
    mine = {c[0] for c in cands}

    def files():
        return (select(m.FileRec.id, m.FileRec.checksum, m.FileRec.size, m.FileRec.storage_path, m.FileRec.server_name,
                       m.FileRec.dedup_of, m.Download.item_id, m.Item.external_id)
                .join(m.Download, m.Download.id == m.FileRec.download_id).join(m.Item, m.Item.id == m.Download.item_id)
                .where(m.Item.job_id == job_id, m.FileRec.checksum.in_(sums), m.FileRec.deleted_at.is_(None)))

    # оригинал группы — самый ранний файл без dedup_of; берём по одному на группу, а не все файлы с такой суммой
    # (иначе при множестве одинаковых файлов каждый пакет читал бы всю группу: квадратичный рост)
    canon: dict[tuple, Any] = {
        (r.checksum, r.size): r for r in s.execute(
            files().where(m.FileRec.dedup_of.is_(None)).ext(distinct_on(m.FileRec.checksum, m.FileRec.size))
            .order_by(m.FileRec.checksum, m.FileRec.size, m.FileRec.id)).all()}
    rows = s.execute(files().where(m.Download.item_id.in_(mine)).order_by(m.FileRec.id)).all()
    updates, cross = [], []
    for r in rows:
        c = canon.get((r.checksum, r.size))
        if c is None or c.id == r.id or c.item_id == r.item_id or r.item_id not in mine or r.dedup_of == c.id:
            continue
        updates.append({"id": r.id, "dedup_of": c.id})
        if c.server_name and c.server_name != w.name:
            cross.append({"external_id": r.external_id, "of": {"server": c.server_name, "path": c.storage_path,
                                                             "external_id": c.external_id, "size": c.size}})
        emit_event(s, op="dedup.linked", worker_id=w.id, job_id=job_id, item_id=r.external_id, result="duplicate",
                   message=f"ID {r.external_id}: файл совпадает по SHA-256 с ID {c.external_id}", data={"of": c.external_id})
    if updates:
        s.execute(update(m.FileRec), updates)
    return cross


def _upsert_metadata(s: Session, rows: list[dict]) -> None:
    stmt = pg_insert(m.MediaMetadata).values(rows)
    ex = stmt.excluded
    cols = ("title", "source_url", "download_url", "mime", "size", "discovered_at", "extra")
    s.execute(stmt.on_conflict_do_update(
        index_elements=[m.MediaMetadata.item_id],
        set_={c: func.coalesce(getattr(ex, c), getattr(m.MediaMetadata, c)) for c in cols}))


def _download_row(w: m.Worker, item: m.Item, r: ItemResult) -> dict:
    done = r.bytes_done if r.bytes_done is not None else ((r.size or 0) if r.status == "completed" else 0)
    return {
        "item_id": item.id, "attempt": r.download_attempt or 1, "worker_id": w.id,
        "status": r.status if r.status in ("downloading", "completed") else "queued",
        "bytes_total": r.size, "bytes_done": done, "checksum": r.checksum,
        "error_code": r.reason_code if (r.reason_code and r.status not in ("completed", "downloading")) else None,
        "finished_at": r.downloaded_at if r.status == "completed" else None,
        "_file": ({"storage_path": r.local_path, "size": r.size, "mime": r.mime, "checksum": r.checksum,
                   "downloaded_at": r.downloaded_at} if (r.status == "completed" and r.local_path) else None),
    }


def _upsert_downloads(s: Session, w: m.Worker, rows: list[dict]) -> None:
    files = {(r["item_id"], r["attempt"]): r.pop("_file") for r in rows}
    stmt = pg_insert(m.Download).values(rows)
    ex = stmt.excluded
    # не затираем известные значения пустыми; статус «completed» не заменяется менее продвинутым
    set_ = {
        "worker_id": ex.worker_id,
        "status": case((m.Download.status == "completed", m.Download.status), else_=ex.status),
        "bytes_total": func.coalesce(ex.bytes_total, m.Download.bytes_total),
        "bytes_done": func.greatest(ex.bytes_done, m.Download.bytes_done),
        "checksum": func.coalesce(ex.checksum, m.Download.checksum),
        "error_code": func.coalesce(ex.error_code, m.Download.error_code),
        "finished_at": func.coalesce(ex.finished_at, m.Download.finished_at),
    }
    returned = s.execute(stmt.on_conflict_do_update(constraint="uq_downloads_item_attempt", set_=set_)
                         .returning(m.Download.id, m.Download.item_id, m.Download.attempt)).all()
    file_rows = []
    for dl_id, item_id, attempt in returned:
        fv = files.get((item_id, attempt))
        if fv:
            file_rows.append({"download_id": dl_id, "server_name": w.name, **fv})
    if file_rows:
        fstmt = pg_insert(m.FileRec).values(file_rows)
        fex = fstmt.excluded
        s.execute(fstmt.on_conflict_do_update(
            constraint="uq_files_download_path",
            set_={c: func.coalesce(getattr(fex, c), getattr(m.FileRec, c))
                  for c in ("size", "mime", "checksum", "server_name", "downloaded_at")}))


def reconcile(s: Session, w: m.Worker, req: ReconcileReq, settled: list | None = None) -> list[dict]:
    """Сверка «что лежит на диске агента» с реестром. Копия считается лишней, если материал этого задания уже подтверждён
    как загруженный ДРУГИМ сервером: так убираются файлы, оставшиеся после гибели агента между загрузкой и отчётом.
    Возвращает [{job_id, external_id}] для удаления на агенте; в `settled` (если передан список) складывает материалы,
    уже подтверждённые за ЭТИМ сервером: агенту их повторно проверять не нужно."""
    mine = {j for (j,) in s.execute(select(m.JobWorker.job_id).where(m.JobWorker.worker_id == w.id))}
    wanted: dict[int, list[int]] = {}
    for it in req.items:
        if it.job_id in mine:
            wanted.setdefault(it.job_id, []).append(it.external_id)
    out: list[dict] = []
    for jid, ids in wanted.items():
        rows = s.execute(select(m.Item.external_id, m.Item.worker_id).where(
            m.Item.job_id == jid, m.Item.external_id.in_(ids), m.Item.status == "completed",
            m.Item.worker_id.is_not(None), m.Item.worker_id != w.id)).all()
        if settled is not None:
            settled += [{"job_id": jid, "external_id": ext} for (ext,) in s.execute(select(m.Item.external_id).where(
                m.Item.job_id == jid, m.Item.external_id.in_(ids), m.Item.status == "completed", m.Item.worker_id == w.id))]
        for ext, owner in rows:
            out.append({"job_id": jid, "external_id": ext})
            emit_event(s, level="WARNING", op="duplicate_download", worker_id=w.id, job_id=jid, item_id=ext,
                       result="reconciled", message=f"ID {ext}: копия на {w.name} лишняя — материал уже загружен другим сервером")
    return out


def record_replicas(s: Session, w: m.Worker, req: ReplicasReq) -> int:
    """Результаты репликации в объектное хранилище (раздел 24). Принимаются только файлы этого сервера."""
    n = 0
    now = s.scalar(select(func.clock_timestamp()))
    for it in req.items:
        for f in it.files:
            if not is_inside_pure(w.storage_path, f.path):
                emit_event(s, level="ERROR", op="path_rejected", worker_id=w.id, job_id=it.job_id, item_id=it.external_id,
                           error_code="path_outside_storage", result="rejected", message="путь реплики вне каталога хранения")
                continue
            rec = s.scalars(
                select(m.FileRec).join(m.Download, m.Download.id == m.FileRec.download_id)
                .join(m.Item, m.Item.id == m.Download.item_id)
                .where(m.Item.job_id == it.job_id, m.Item.external_id == it.external_id,
                       m.FileRec.storage_path == f.path, m.FileRec.server_name == w.name).with_for_update()).first()
            if rec is None:
                continue
            if f.error:
                rec.replica_error = f.error[:128]
            else:
                rec.replica_uri, rec.replica_etag, rec.replicated_at, rec.replica_error = f.uri, (f.etag or "")[:80], now, None
            n += 1
        if it.files:
            emit_event(s, level="WARNING" if any(f.error for f in it.files) else "INFO", op="replica.saved",
                       worker_id=w.id, job_id=it.job_id, item_id=it.external_id,
                       result="error" if any(f.error for f in it.files) else "ok",
                       message=f"ID {it.external_id}: реплик сохранено {sum(1 for f in it.files if not f.error)}/{len(it.files)}")
    return n
