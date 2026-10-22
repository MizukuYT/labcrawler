"""Сервис заданий: создание, жизненный цикл, живое изменение параметров, повтор ошибочных (разд. 5.1, 11.3, 19)."""
from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from lc_common.states import ITEM_FINAL, InvalidTransition, ItemStatus, JobState, apply_event
from lc_coordinator import models as m
from lc_coordinator.config import JobConfig, ServerCfg, effective_threads
from lc_coordinator.security import issue_enrollment_token
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services.desired import refresh_desired


class JobError(Exception):
    status = 400


class NotFound(JobError):
    status = 404


class Conflict(JobError):
    status = 409


class QuotaExceeded(JobError):
    status = 403


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_job(s: Session, job_id: int, lock: bool = False) -> m.Job:
    q = select(m.Job).where(m.Job.id == job_id)
    if lock:
        # FOR NO KEY UPDATE, а не FOR UPDATE: ключ задания не меняется, а вставка записей с внешним ключом на задание
        # (элементы, события) берёт FOR KEY SHARE — с FOR UPDATE она ждала бы lease/complete и давала взаимоблокировки
        q = q.with_for_update(key_share=True)
    job = s.scalars(q).first()
    if not job:
        raise NotFound(f"задание {job_id} не найдено")
    return job


def _upsert_worker(s: Session, sc: ServerCfg) -> tuple[m.Worker, str | None]:
    w = s.scalars(select(m.Worker).where(m.Worker.name == sc.name)).first()
    token = None
    if w is None:
        w = m.Worker(name=sc.name, host=sc.host, storage_path=sc.storage_path)
        s.add(w)
    w.host, w.ssh_port, w.ssh_user = sc.host, sc.ssh_port, sc.ssh_user
    w.auth_method = sc.auth_method
    w.ssh_key_ref = sc.ssh_key or sc.ssh_password_ref
    w.storage_path, w.min_free_space_gb = sc.storage_path, sc.min_free_space_gb
    w.threads, w.rate_limit_rps = sc.threads, sc.rate_limit_rps
    s.flush()
    if w.token_hash is None:
        token = issue_enrollment_token(s, w)
    return w, token


def register_server(s: Session, sc: ServerCfg, user=None, ip: str | None = None) -> tuple[m.Worker, str | None]:
    """Добавить сервер в реестр (без привязки к заданию): его потом можно выбрать при создании любого задания."""
    w, tok = _upsert_worker(s, sc)
    audit(s, user=user, action="server.register", target_type="worker", target_id=w.id, ip=ip,
          details={"name": sc.name, "host": sc.host})
    emit_event(s, op="server.register", worker_id=w.id, message=f"сервер {sc.name} ({sc.host}) добавлен в реестр")
    return w, tok


def server_cfg_of(w: m.Worker, threads: int | None = None) -> ServerCfg:
    """Настройки сервера из реестра (то, что ввели при добавлении) — для включения в задание."""
    data: dict = {"name": w.name, "host": w.host, "ssh_port": w.ssh_port or 22, "ssh_user": w.ssh_user,
                  "auth_method": w.auth_method or "key", "storage_path": w.storage_path,
                  "min_free_space_gb": w.min_free_space_gb or 0, "threads": threads or w.threads or 8,
                  "rate_limit_rps": w.rate_limit_rps}
    if (w.auth_method or "key") == "password_ref":
        data["ssh_password_ref"] = w.ssh_key_ref
    else:
        data["ssh_key"] = w.ssh_key_ref
    return ServerCfg.model_validate({k: v for k, v in data.items() if v is not None})


def auto_chunk_size(range_from: int, range_to: int | None, n_servers: int) -> int:
    """Размер блока по умолчанию: небольшой диапазон делится минимум на ~3 блока на сервер, иначе все серверы, кроме одного, простаивают
    (блок на 1000 ID при диапазоне в 500 ID достался бы одному серверу). Для большого и бесконечного диапазона — 1000."""
    if range_to is None:
        return 1000
    total = max(1, range_to - range_from + 1)
    return max(10, min(1000, -(-total // (max(1, n_servers) * 3))))


def build_simple_config(s: Session, *, range_from: int | None, range_to: int | None, servers: list[str],
                        threads: dict[str, int] | None = None, rate_limit_rps: float = 5.0, chunk_size: int | None = None,
                        max_retries: int = 4, request_timeout_s: float = 20.0, url_template: str | None = None,
                        stop_on_consecutive_missing: int | None = None) -> JobConfig:
    """Конфигурация задания из простой формы: диапазон, выбранные серверы из реестра, скорость; остальное — разумные значения."""
    if not servers:
        raise JobError("Выберите хотя бы один сервер (добавить новый можно на странице «Серверы»).")
    rng: dict = {"from": range_from or 0}
    if range_to is not None:
        rng["to"] = range_to
    if chunk_size is None:
        chunk_size = auto_chunk_size(range_from or 0, range_to, len(servers))
    job: dict = {"range": rng, "global_rate_limit_rps": rate_limit_rps, "chunk_size": chunk_size, "max_retries": max_retries,
                 "request_timeout_seconds": request_timeout_s, "stop_on_consecutive_missing": stop_on_consecutive_missing}
    if url_template:
        job["url_template"] = url_template
    cfgs = []
    for name in servers:
        w = s.scalars(select(m.Worker).where(m.Worker.name == name)).first()
        if w is None:
            raise NotFound(f"сервер {name!r} не найден")
        cfgs.append(server_cfg_of(w, (threads or {}).get(name)).model_dump(exclude_none=True))
    return JobConfig.model_validate({"job": job, "servers": cfgs})


def create_job(s: Session, cfg: JobConfig, user, name: str = "", ip: str | None = None) -> tuple[m.Job, dict[str, str]]:
    from lc_coordinator.services import quotas

    quotas.check_create(s, user, cfg)
    r = cfg.job.range
    job = m.Job(
        name=name or f"job-{int(utcnow().timestamp())}", state=JobState.created.value, config=cfg.to_storable(),
        range_start=r.start, range_end=r.end, next_start=r.start, chunk_size=cfg.job.chunk_size,
        lease_seconds=cfg.job.lease_seconds, created_by=getattr(user, "id", None),
    )
    s.add(job)
    s.flush()
    tokens: dict[str, str] = {}
    for sc in cfg.servers:
        w, tok = _upsert_worker(s, sc)
        if tok:
            tokens[sc.name] = tok
        s.add(m.JobWorker(job_id=job.id, worker_id=w.id, threads=effective_threads(sc, cfg.job),
                          rate_limit_rps=sc.rate_limit_rps, download_threads=sc.download_threads,
                          standby=sc.standby, enabled=not sc.standby))
    s.flush()
    refresh_desired(s, job)
    audit(s, user=user, action="job.create", target_type="job", target_id=job.id, ip=ip,
          details={"range": [r.start, r.end], "servers": [x.name for x in cfg.servers]})
    emit_event(s, op="job.create", job_id=job.id, message=f"создано задание {job.name}", result="ok")
    return job, tokens


# ----------------------------------------------------------------- жизненный цикл

def _go(s: Session, job: m.Job, event: str, user=None, ip: str | None = None, reason: str | None = None) -> m.Job:
    try:
        new = apply_event(JobState(job.state), event)
    except InvalidTransition as e:
        raise Conflict(str(e)) from None
    old = job.state
    job.state = new.value
    if reason:
        job.stop_reason = reason
    if new == JobState.running and job.started_at is None:
        job.started_at = utcnow()
    if new in (JobState.completed, JobState.stopped, JobState.failed):
        job.finished_at = utcnow()
    audit(s, user=user, action=f"job.{event}", target_type="job", target_id=job.id, ip=ip,
          details={"from": old, "to": new.value, "reason": reason})
    emit_event(s, op=f"job.{event}", job_id=job.id, message=f"{old} -> {new.value}", result="ok",
               data={"reason": reason} if reason else None)
    s.flush()
    refresh_desired(s, job)
    return job


def active_leases(s: Session, job_id: int) -> int:
    return s.scalar(select(func.count()).select_from(m.RangeChunk).where(
        m.RangeChunk.job_id == job_id, m.RangeChunk.status == "leased", m.RangeChunk.lease_expires_at > func.now()
    )) or 0


def settle(s: Session, job: m.Job) -> m.Job:
    """pausing -> paused и stopping -> stopped, когда не осталось действующих аренд."""
    if job.state in (JobState.pausing.value, JobState.stopping.value):
        # просроченные аренды возвращаем в очередь, чтобы они не блокировали переход
        s.execute(update(m.RangeChunk).where(
            m.RangeChunk.job_id == job.id, m.RangeChunk.status == "leased", m.RangeChunk.lease_expires_at <= func.now()
        ).values(status="queued", leased_by=None, lease_expires_at=None, attempt=m.RangeChunk.attempt + 1))
        if active_leases(s, job.id) == 0:
            _go(s, job, "paused_done" if job.state == JobState.pausing.value else "stopped_done")
    return job


def start(s, job_id, user=None, ip=None):
    from lc_coordinator.services import quotas

    job = get_job(s, job_id, lock=True)
    quotas.check_start(s, user, job)
    _go(s, job, "start", user, ip)
    try:
        JobConfig.model_validate(job.config)  # validating: конфигурация должна оставаться корректной
    except Exception as e:  # noqa: BLE001
        _go(s, job, "validation_failed", user, ip, reason=f"config_error: {e.__class__.__name__}")
        return job
    return _go(s, job, "validated", user, ip)


def pause(s, job_id, user=None, ip=None):
    job = get_job(s, job_id, lock=True)
    _go(s, job, "pause", user, ip)
    return settle(s, job)


def resume(s, job_id, user=None, ip=None):
    from lc_coordinator.services import quotas

    job = get_job(s, job_id, lock=True)
    quotas.check_start(s, user, job)
    return _go(s, job, "resume", user, ip)


def stop(s, job_id, user=None, ip=None, reason="user_stop"):
    job = get_job(s, job_id, lock=True)
    _go(s, job, "stop", user, ip, reason=reason)
    return settle(s, job)


def finish(s, job: m.Job, reason: str = "range_completed"):
    return _go(s, job, "finish", reason=reason)


def fail_job(s, job: m.Job, reason: str):
    try:
        return _go(s, job, "fail", reason=reason)
    except Conflict:
        return job


def restart(s, job_id, user=None, ip=None):
    """Явный перезапуск = новая попытка: курсор и блоки сбрасываются, найденные результаты остаются."""
    job = get_job(s, job_id, lock=True)
    _go(s, job, "restart", user, ip)
    s.execute(delete(m.RangeChunk).where(m.RangeChunk.job_id == job.id))
    job.attempt_no += 1
    job.next_start = job.range_start
    job.finished_at = None
    job.stop_reason = None
    return job


# ----------------------------------------------------------------- живые изменения

def update_live(s: Session, job_id: int, user=None, ip=None, *, threads: dict[str, int] | None = None,
                threads_global: int | None = None, global_rate_limit_rps: float | None = None,
                download_rate_limit_rps: float | None = None, worker_rate_limits: dict[str, float | None] | None = None,
                max_connections: int | None = None, download_threads: dict[str, int] | None = None,
                bandwidth_limit_mbps: float | None = None, bandwidth_auto: bool | None = None) -> m.Job:
    """Изменение потоков и ограничений скорости без остановки задания (раздел 11.3)."""
    job = get_job(s, job_id, lock=True)
    cfg = json.loads(json.dumps(job.config))
    jc = cfg.setdefault("job", {})
    changes: dict[str, Any] = {}
    if threads_global is not None:
        if threads_global < 1:
            raise JobError("threads должно быть >= 1")
        jc["threads"] = threads_global
        changes["threads_global"] = threads_global
    if global_rate_limit_rps is not None:
        if global_rate_limit_rps <= 0:
            raise JobError("global_rate_limit_rps должно быть > 0")
        jc["global_rate_limit_rps"] = global_rate_limit_rps
        changes["global_rate_limit_rps"] = global_rate_limit_rps
    if download_rate_limit_rps is not None:
        jc["download_rate_limit_rps"] = download_rate_limit_rps
        changes["download_rate_limit_rps"] = download_rate_limit_rps
    if max_connections is not None:
        jc["max_connections"] = max_connections
        changes["max_connections"] = max_connections
    if bandwidth_limit_mbps is not None:
        if bandwidth_limit_mbps < 0:
            raise JobError("bandwidth_limit_mbps должно быть >= 0 (0 — снять ограничение)")
        jc.setdefault("bandwidth", {})["limit_mbps"] = bandwidth_limit_mbps or None
        changes["bandwidth_limit_mbps"] = bandwidth_limit_mbps
    if bandwidth_auto is not None:
        jc.setdefault("bandwidth", {})["auto"] = bandwidth_auto
        changes["bandwidth_auto"] = bandwidth_auto
    job.config = cfg
    links = {l.worker_id: l for l in s.scalars(select(m.JobWorker).where(m.JobWorker.job_id == job.id))}
    by_name = {w.name: w for w in s.scalars(select(m.Worker).where(m.Worker.id.in_(links.keys())))} if links else {}
    for name, n in (threads or {}).items():
        if name not in by_name:
            raise NotFound(f"сервер {name!r} не входит в задание")
        if n < 1:
            raise JobError("число потоков должно быть >= 1")
        links[by_name[name].id].threads = n
        changes.setdefault("threads", {})[name] = n
    for name, n in (download_threads or {}).items():
        if name not in by_name:
            raise NotFound(f"сервер {name!r} не входит в задание")
        if n < 1:
            raise JobError("download_threads должно быть >= 1")
        links[by_name[name].id].download_threads = n
        changes.setdefault("download_threads", {})[name] = n
    for name, rps in (worker_rate_limits or {}).items():
        if name not in by_name:
            raise NotFound(f"сервер {name!r} не входит в задание")
        links[by_name[name].id].rate_limit_rps = rps
        changes.setdefault("worker_rate_limits", {})[name] = rps
    job.desired_version += 1
    s.flush()
    refresh_desired(s, job)
    audit(s, user=user, action="job.update_live", target_type="job", target_id=job.id, ip=ip, details=changes)
    emit_event(s, op="job.update_live", job_id=job.id, message="изменены параметры на лету", data=changes)
    return job


def add_server(s: Session, job_id: int, sc: ServerCfg, user=None, ip=None) -> tuple[m.Worker, str | None]:
    """Добавление сервера без остановки задания (раздел 18)."""
    job = get_job(s, job_id, lock=True)
    jcfg = JobConfig.model_validate({**job.config, "servers": []})
    th = effective_threads(sc, jcfg.job)
    w, tok = _upsert_worker(s, sc)
    link = s.get(m.JobWorker, (job.id, w.id))
    if link is None:
        s.add(m.JobWorker(job_id=job.id, worker_id=w.id, threads=th, rate_limit_rps=sc.rate_limit_rps,
                          download_threads=sc.download_threads, standby=sc.standby, enabled=not sc.standby))
    else:
        link.enabled, link.threads, link.standby = not sc.standby, th, sc.standby
    s.flush()
    refresh_desired(s, job)
    audit(s, user=user, action="server.add", target_type="worker", target_id=w.id, ip=ip,
          details={"name": sc.name, "job_id": job.id})
    emit_event(s, op="server.add", job_id=job.id, worker_id=w.id, message=f"добавлен сервер {sc.name}")
    return w, tok


def set_server_enabled(s: Session, job_id: int, name: str, enabled: bool, user=None, ip=None) -> m.JobWorker:
    job = get_job(s, job_id, lock=True)
    w = s.scalars(select(m.Worker).where(m.Worker.name == name)).first()
    link = s.get(m.JobWorker, (job.id, w.id)) if w else None
    if link is None:
        raise NotFound(f"сервер {name!r} не входит в задание")
    link.enabled = enabled
    s.flush()
    refresh_desired(s, job)
    audit(s, user=user, action="server.enable" if enabled else "server.disable", target_type="worker",
          target_id=w.id, ip=ip, details={"job_id": job.id})
    emit_event(s, op="server.enable" if enabled else "server.disable", job_id=job.id, worker_id=w.id,
               message=f"сервер {name} {'включён' if enabled else 'отключён'}")
    return link


RETRYABLE = (ItemStatus.failed.value, ItemStatus.retry_wait.value, ItemStatus.rate_limited.value,
             ItemStatus.cancelled.value)


def retry_failed(s: Session, job_id: int, user=None, ip=None) -> int:
    """Возвращает ошибочные элементы в обработку: затронутые завершённые блоки получают retry_ids."""
    job = get_job(s, job_id, lock=True)
    rows = s.execute(
        select(m.Item.chunk_id, m.Item.external_id).where(
            m.Item.job_id == job.id, m.Item.status.in_(RETRYABLE), m.Item.chunk_id.is_not(None))
    ).all()
    by_chunk: dict[int, list[int]] = {}
    for cid, ext in rows:
        by_chunk.setdefault(cid, []).append(ext)
    n = 0
    for cid, ids in by_chunk.items():
        ch = s.scalars(select(m.RangeChunk).where(m.RangeChunk.id == cid).with_for_update()).first()
        if ch is None or ch.status not in ("done", "failed"):
            continue  # активные блоки сами дойдут до этих ID
        ids.sort()
        ch.retry_ids, ch.next_id, ch.status = ids, ids[0], "queued"
        ch.leased_by, ch.lease_expires_at, ch.attempt = None, None, ch.attempt + 1
        s.execute(update(m.Item).where(m.Item.job_id == job.id, m.Item.external_id.in_(ids),
                                       m.Item.status.in_(RETRYABLE)).values(status="pending"))
        n += len(ids)
    if n:
        if job.state == JobState.completed.value:
            _go(s, job, "retry", user, ip)
    audit(s, user=user, action="job.retry_failed", target_type="job", target_id=job.id, ip=ip, details={"items": n})
    emit_event(s, op="job.retry_failed", job_id=job.id, message=f"возвращено в обработку: {n}", data={"items": n})
    return n


# ----------------------------------------------------------------- статистика и выборки

def job_stats(s: Session, job: m.Job) -> dict:
    counts = dict(s.execute(select(m.Item.status, func.count()).where(m.Item.job_id == job.id)
                            .group_by(m.Item.status)).all())
    total_items = sum(counts.values())
    processed = total_items - counts.get("pending", 0) - counts.get("checking", 0)
    found = s.scalar(select(func.count()).select_from(m.MediaMetadata).join(m.Item, m.Item.id == m.MediaMetadata.item_id)
                     .where(m.Item.job_id == job.id)) or 0
    bytes_total = s.scalar(
        select(func.coalesce(func.sum(m.FileRec.size), 0)).select_from(m.FileRec)
        .join(m.Download, m.Download.id == m.FileRec.download_id)
        .join(m.Item, m.Item.id == m.Download.item_id).where(m.Item.job_id == job.id)) or 0
    chunk_counts = dict(s.execute(select(m.RangeChunk.status, func.count()).where(m.RangeChunk.job_id == job.id)
                                  .group_by(m.RangeChunk.status)).all())
    total = None if job.range_end is None else job.range_end - job.range_start + 1
    return {
        "total_ids": total, "processed": processed, "found": found,
        "downloaded": counts.get("completed", 0), "bytes_downloaded": int(bytes_total),
        "errors": counts.get("failed", 0) + counts.get("retry_wait", 0) + counts.get("rate_limited", 0),
        "by_status": counts, "chunks": chunk_counts,
    }


def job_out(s: Session, job: m.Job, with_stats: bool = True) -> dict:
    d = {
        "id": job.id, "name": job.name, "state": job.state, "attempt_no": job.attempt_no,
        "range": {"from": job.range_start, "to": job.range_end}, "chunk_size": job.chunk_size,
        "lease_seconds": job.lease_seconds, "stop_reason": job.stop_reason,
        "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
        "desired_version": job.desired_version,
    }
    if with_stats:
        d["stats"] = job_stats(s, job)
    return d


ITEM_COLUMNS = ["id", "status", "reason_code", "http_status", "attempts", "worker", "title", "source_url",
                "download_url", "mime", "size", "checksum", "local_path", "discovered_at", "downloaded_at",
                "dedup_of_item", "replica_uri"]


def list_items(s: Session, job_id: int, *, status: str | None = None, worker: str | None = None,
               from_id: int | None = None, to_id: int | None = None, q: str | None = None,
               limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
    limit = max(1, min(limit, 10000))
    f = (
        select(m.FileRec.storage_path, m.FileRec.checksum, m.FileRec.downloaded_at, m.FileRec.replica_uri,
               m.FileRec.dedup_of, m.Download.item_id)
        .join(m.Download, m.Download.id == m.FileRec.download_id).where(m.FileRec.deleted_at.is_(None))
        .order_by(m.Download.item_id, m.FileRec.id.desc()).distinct(m.Download.item_id).subquery()
    )
    canon_f, canon_d, canon_i = aliased(m.FileRec), aliased(m.Download), aliased(m.Item)      # оригинал, на который ссылается дубликат
    cond = [m.Item.job_id == job_id]
    if status:
        sts = [x.strip() for x in status.split(",") if x.strip()]
        bad = [x for x in sts if x not in {e.value for e in ItemStatus}]
        if bad:
            raise JobError(f"неизвестный статус: {bad}")
        cond.append(m.Item.status.in_(sts))
    if worker:
        cond.append(m.Worker.name == worker)
    if from_id is not None:
        cond.append(m.Item.external_id >= from_id)
    if to_id is not None:
        cond.append(m.Item.external_id <= to_id)
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cond.append(m.MediaMetadata.title.ilike(like, escape="\\"))
    base = (select(m.Item, m.MediaMetadata, m.Worker.name, f.c.storage_path, f.c.checksum, f.c.downloaded_at,
                   f.c.replica_uri, canon_i.external_id)
            .select_from(m.Item)
            .outerjoin(m.MediaMetadata, m.MediaMetadata.item_id == m.Item.id)
            .outerjoin(m.Worker, m.Worker.id == m.Item.worker_id)
            .outerjoin(f, f.c.item_id == m.Item.id)
            .outerjoin(canon_f, canon_f.id == f.c.dedup_of).outerjoin(canon_d, canon_d.id == canon_f.download_id)
            .outerjoin(canon_i, canon_i.id == canon_d.item_id).where(and_(*cond)))
    total = s.scalar(select(func.count()).select_from(base.with_only_columns(m.Item.id).subquery())) or 0
    rows = s.execute(base.order_by(m.Item.external_id).limit(limit).offset(offset)).all()
    out = []
    for it, md, wname, path, checksum, dl_at, replica, dup_item in rows:
        out.append({
            "id": it.external_id, "status": it.status, "reason_code": it.reason_code, "http_status": it.http_status,
            "attempts": it.attempts, "worker": wname, "title": md.title if md else None,
            "source_url": md.source_url if md else None, "download_url": md.download_url if md else None,
            "mime": md.mime if md else None, "size": md.size if md else None, "checksum": checksum,
            "local_path": path, "discovered_at": md.discovered_at if md else None, "downloaded_at": dl_at,
            "dedup_of_item": dup_item, "replica_uri": replica,
        })
    return out, total


def _csv_safe(v: Any) -> Any:
    """Защита от CSV-инъекций: ячейки, начинающиеся с = + - @, экранируются апострофом."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def items_to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    w.writerow(ITEM_COLUMNS)
    for r in rows:
        w.writerow([_csv_safe(r.get(c)) for c in ITEM_COLUMNS])
    return buf.getvalue()


def list_events(s: Session, job_id: int | None = None, *, level: str | None = None, worker_id: uuid.UUID | None = None,
                item_id: int | None = None, q: str | None = None, status: str | None = None,
                since: datetime | None = None, until: datetime | None = None, limit: int = 200,
                offset: int = 0) -> list[m.Event]:
    cond = []
    if job_id is not None:
        cond.append(m.Event.job_id == job_id)
    if level:
        cond.append(m.Event.level == level.upper())
    if worker_id:
        cond.append(m.Event.worker_id == worker_id)
    if item_id is not None:
        cond.append(m.Event.item_id == item_id)
    if status:
        cond.append(or_(m.Event.result == status, m.Event.error_code == status))
    if since:
        cond.append(m.Event.ts >= since)
    if until:
        cond.append(m.Event.ts <= until)
    if q:
        like = "%" + q.replace("%", "\\%").replace("_", "\\_") + "%"
        cond.append(m.Event.message.ilike(like, escape="\\"))
    return list(s.scalars(select(m.Event).where(*cond).order_by(m.Event.id.desc())
                          .limit(max(1, min(limit, 2000))).offset(offset)))
