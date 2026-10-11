"""Идемпотентное сохранение результатов агента (разделы 7, 8, 13, критерий 5).

Повторная отправка того же батча (at-least-once) не создаёт дубликатов: items/media_metadata/downloads/files
защищены уникальными ключами, статус не откатывается (merge_status), контрольная точка и результаты
записываются в одной транзакции.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from fastapi import HTTPException

from lc_common.paths import is_inside_pure
from lc_common.schemas import ItemResult, ProgressReq
from lc_common.states import ItemStatus, merge_status
from lc_coordinator import models as m
from lc_coordinator.services import leasing
from lc_coordinator.services.audit import emit_event

VALID_STATUSES = {e.value for e in ItemStatus}


def save_progress(s: Session, w: m.Worker, req: ProgressReq) -> dict:
    # 1. fencing + контрольная точка: устаревший агент отклоняется целиком (StaleLease -> 409)
    ch = leasing.checkpoint(s, req.chunk_id, w.id, req.attempt, req.next_id)
    saved = save_items(s, w, ch, req.items)
    return {"saved": saved, "next_id": ch.next_id, "lease_expires_at": ch.lease_expires_at}


def save_items(s: Session, w: m.Worker, ch: m.RangeChunk, items: list[ItemResult]) -> int:
    if not items:
        return 0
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
    ids = [i.external_id for i in items]
    existing = {i.external_id: i for i in s.scalars(
        select(m.Item).where(m.Item.job_id == ch.job_id, m.Item.external_id.in_(ids)).with_for_update())}
    missing = [i for i in ids if i not in existing]
    if missing:
        s.execute(pg_insert(m.Item).values(
            [{"job_id": ch.job_id, "external_id": i, "status": "pending", "attempts": 0} for i in set(missing)]
        ).on_conflict_do_nothing(constraint="uq_items_job_external"))
        s.flush()
        for i in s.scalars(select(m.Item).where(m.Item.job_id == ch.job_id, m.Item.external_id.in_(missing))
                           .with_for_update()):
            existing[i.external_id] = i
    n = 0
    for r in items:
        _apply(s, w, ch, existing[r.external_id], r)
        n += 1
    s.flush()
    return n


def _apply(s: Session, w: m.Worker, ch: m.RangeChunk, item: m.Item, r: ItemResult) -> None:
    old = ItemStatus(item.status) if item.status else None
    already_done_elsewhere = (old == ItemStatus.completed and item.worker_id not in (None, w.id)
                              and r.status in ("completed", "downloading", "download_queued"))
    new = merge_status(old if item.status != "pending" else None, ItemStatus(r.status))
    changed = new.value != item.status
    item.status = new.value
    item.attempts = max(item.attempts or 0, r.attempts or 0)
    if changed or r.reason_code:
        item.reason_code = r.reason_code if changed else (item.reason_code or r.reason_code)
    if r.http_status is not None and (changed or item.http_status is None):
        item.http_status = r.http_status
    item.chunk_id = ch.id
    if not already_done_elsewhere:
        item.worker_id = w.id
    else:
        emit_event(s, level="WARNING", op="duplicate_download", worker_id=w.id, job_id=ch.job_id, chunk_id=ch.id,
                   item_id=item.external_id, result="ignored",
                   message=f"ID {item.external_id} уже загружен другим сервером; повтор игнорируется")
        return
    if new == ItemStatus.completed and r.status != "completed":
        return  # запоздалое «found» после «completed»: метаданные уже есть
    # метаданные есть только у найденных материалов (source_url есть у любого результата и признаком не служит)
    if any(v is not None for v in (r.title, r.download_url, r.mime, r.size, r.extra)):
        _upsert_metadata(s, item, r)
    if r.status in ("downloading", "completed", "download_queued") or r.local_path:
        _upsert_download(s, w, item, r)


def _upsert_metadata(s: Session, item: m.Item, r: ItemResult) -> None:
    vals = {k: v for k, v in dict(title=r.title, source_url=r.source_url, download_url=r.download_url, mime=r.mime,
                                  size=r.size, discovered_at=r.discovered_at, extra=r.extra).items() if v is not None}
    stmt = pg_insert(m.MediaMetadata).values(item_id=item.id, **vals)
    s.execute(stmt.on_conflict_do_update(index_elements=[m.MediaMetadata.item_id], set_=vals))


def _upsert_download(s: Session, w: m.Worker, item: m.Item, r: ItemResult) -> None:
    attempt = r.download_attempt or 1
    vals = {"worker_id": w.id, "status": r.status if r.status in ("downloading", "completed") else "queued",
            "bytes_total": r.size, "bytes_done": r.bytes_done if r.bytes_done is not None else (r.size or 0)
            if r.status == "completed" else (r.bytes_done or 0)}
    if r.checksum:
        vals["checksum"] = r.checksum
    if r.reason_code and r.status not in ("completed", "downloading"):
        vals["error_code"] = r.reason_code
    if r.status == "completed":
        vals["finished_at"] = r.downloaded_at
    stmt = pg_insert(m.Download).values(item_id=item.id, attempt=attempt, **vals)
    dl_id = s.execute(stmt.on_conflict_do_update(constraint="uq_downloads_item_attempt", set_=vals)
                      .returning(m.Download.id)).scalar_one()
    if r.status == "completed" and r.local_path:
        fv = {"size": r.size, "mime": r.mime, "checksum": r.checksum, "server_name": w.name,
              "downloaded_at": r.downloaded_at}
        fstmt = pg_insert(m.FileRec).values(download_id=dl_id, storage_path=r.local_path, **fv)
        s.execute(fstmt.on_conflict_do_update(constraint="uq_files_download_path", set_=fv))
