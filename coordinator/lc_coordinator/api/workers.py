"""API воркеров и агентов (раздел 16)."""
from __future__ import annotations

import hmac
import uuid
from datetime import datetime
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common.schemas import (
    CompleteReq, FailReq, HeartbeatReq, HeartbeatResp, LeasedChunk, ProgressReq, ReconcileReq, RegisterReq, RegisterResp,
    ReplicasReq,
)
from lc_coordinator import models as m
from lc_coordinator.config import ServerCfg
from lc_coordinator.db import get_session
from lc_coordinator.security import (
    CurrentUser, Role, check_agent_api, issue_enrollment_token, require_role, require_worker, sha256_hex,
)
from lc_coordinator.services import balancer, ingest, leasing
from lc_coordinator.services import forecast as forecastsvc
from lc_coordinator.services import workers as wsvc
from lc_coordinator.services.audit import audit, emit_event
from lc_coordinator.services import alerts as alertsvc

router = APIRouter(prefix="/api/workers", tags=["workers"])
viewer = require_role(Role.viewer)
operator = require_role(Role.operator)


def ip_of(request: Request) -> str | None:
    return request.client.host if request.client else None


# ------------------------------------------------------------- агентские методы

@router.post("/register", response_model=RegisterResp)
def register(req: RegisterReq, request: Request, s: Session = Depends(get_session)):
    check_agent_api(request.headers.get("X-Agent-Api"))
    return wsvc.register(s, req, ip_of(request), request.app.state.settings)


@router.post("/{worker_id}/heartbeat", response_model=HeartbeatResp)
def heartbeat(worker_id: uuid.UUID, req: HeartbeatReq, request: Request, w: m.Worker = Depends(require_worker),
              s: Session = Depends(get_session)):
    return wsvc.heartbeat(s, w, req, ip_of(request), request.app.state.settings)


@router.post("/{worker_id}/lease", response_model=LeasedChunk, responses={204: {"description": "нет работы"}})
def lease(worker_id: uuid.UUID, request: Request, w: m.Worker = Depends(require_worker),
          s: Session = Depends(get_session)):
    cfg = request.app.state.settings
    desired = w.desired or {}
    threads = int(desired.get("threads") or w.threads or 8)
    dl_threads = int(desired.get("download_threads") or max(1, min(threads, max(2, threads // 2))))
    # не больше двух загрузок на поток; очередь загрузок ограничена (backpressure): иначе сервер копит файлы и не успевает
    policy = balancer.Policy(
        cpu_limit=cfg.balancer_cpu_limit, ram_limit=cfg.balancer_ram_limit,
        max_active_downloads=2 * threads, max_queued_downloads=4 * max(dl_threads, 2),
        disk_io_limit_bps=cfg.balancer_disk_io_limit_mbs * 1_000_000 if cfg.balancer_disk_io_limit_mbs else None,
        net_limit_bps=cfg.balancer_net_limit_mbps * 1_000_000 / 8 if cfg.balancer_net_limit_mbps else None)

    def gate(worker: m.Worker) -> None:
        d = balancer.can_lease(wsvc.snapshot(s, worker), policy)
        if d.allowed and forecastsvc.should_deny(forecastsvc.for_worker(s, worker, wsvc.db_now(s))):
            d = balancer.Decision(False, "disk_forecast")      # место закончится в ближайшие секунды
        res = dict(worker.resources or {})
        if not d.allowed:
            if res.get("lease_denied") != d.reason:   # событие только при смене причины, без спама
                emit_event(s, level="WARNING", op="lease.denied", worker_id=worker.id, error_code=d.reason,
                           result="denied", message=f"{worker.name}: выдача блоков приостановлена ({d.reason})")
            res["lease_denied"] = d.reason
            worker.resources = res
            s.commit()
            raise leasing.LeaseDenied(d.reason)
        if res.get("lease_denied"):
            res.pop("lease_denied")
            worker.resources = res
            emit_event(s, op="lease.allowed", worker_id=worker.id, result="ok",
                       message=f"{worker.name}: выдача блоков возобновлена")

    try:
        chunk = leasing.lease(s, w.id, gate=gate, trace_sample=cfg.trace_sample)
    except leasing.LeaseDenied as e:
        return Response(status_code=204, headers={"X-Lease-Denied": e.reason})
    if chunk is None:
        return Response(status_code=204)
    if chunk.trace_id:      # аренда — корневой спан трейса блока; id корня выводится из trace_id
        request.state.trace_id, request.state.span_id, request.state.span_is_root = chunk.trace_id, chunk.trace_id[:16], True
        request.state.span_ctx = {"job_id": chunk.job_id, "chunk_id": chunk.chunk_id,
                                  "attrs": {"attempt": chunk.attempt, "ids": chunk.range_end - chunk.range_start + 1,
                                            "worker": w.name}}
    return chunk


def _trace(request: Request, w: m.Worker, chunk_id: int, spans) -> None:
    """Спаны агента -> общий буфер трассировки; контекст блока для серверного спана."""
    request.state.span_ctx = {"chunk_id": chunk_id, "attrs": {"worker": w.name}}
    store = getattr(request.app.state, "traces", None)
    if store is not None and spans:
        store.add_many([sp.model_dump() for sp in spans], worker_id=w.id, chunk_id=chunk_id)


@router.post("/{worker_id}/progress")
def progress(worker_id: uuid.UUID, req: ProgressReq, request: Request, w: m.Worker = Depends(require_worker),
             s: Session = Depends(get_session)):
    _trace(request, w, req.chunk_id, req.spans)
    try:
        return ingest.save_progress(s, w, req)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None


@router.post("/{worker_id}/complete")
def complete(worker_id: uuid.UUID, req: CompleteReq, request: Request, w: m.Worker = Depends(require_worker),
             s: Session = Depends(get_session)):
    _trace(request, w, req.chunk_id, req.spans)
    try:
        ch = leasing.complete(s, req.chunk_id, w.id, req.attempt)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None
    return {"chunk_id": ch.id, "status": ch.status}


@router.post("/{worker_id}/fail")
def fail(worker_id: uuid.UUID, req: FailReq, request: Request, w: m.Worker = Depends(require_worker),
         s: Session = Depends(get_session)):
    _trace(request, w, req.chunk_id, req.spans)
    try:
        ch = leasing.fail(s, req.chunk_id, w.id, req.attempt, req.error_code, req.next_id, req.message)
    except leasing.StaleLease as e:
        s.rollback()
        raise HTTPException(409, str(e)) from None
    return {"chunk_id": ch.id, "status": ch.status}


@router.post("/{worker_id}/reconcile")
def reconcile(worker_id: uuid.UUID, req: ReconcileReq, w: m.Worker = Depends(require_worker),
              s: Session = Depends(get_session)):
    """Сверка файлов на диске агента: возвращает материалы, уже загруженные другим сервером (копию можно удалить)."""
    settled: list = []
    dups = ingest.reconcile(s, w, req, settled)
    return {"duplicates": dups, "settled": settled}


@router.post("/{worker_id}/replicas")
def replicas(worker_id: uuid.UUID, req: ReplicasReq, w: m.Worker = Depends(require_worker),
             s: Session = Depends(get_session)):
    """Результаты репликации файлов в объектное хранилище (раздел 24)."""
    return {"saved": ingest.record_replicas(s, w, req)}


# ------------------------------------------------------------- пользовательские методы

class WorkerPatch(BaseModel):
    status: str | None = None          # enabled | disabled
    threads: int | None = None
    rate_limit_rps: float | None = None
    host: str | None = None
    min_free_space_gb: float | None = None   # резерв свободного места; ниже — выдача блоков приостанавливается


def _out(s: Session, w: m.Worker, now: datetime) -> dict:
    d = wsvc.worker_out(w, now, wsvc.current_chunks(s, w.id))
    f = forecastsvc.for_worker(s, w, now)
    d["disk_forecast"] = f.to_dict() if f else None       # прогноз заполнения диска (раздел 24)
    return d


@router.get("")
def list_workers(user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    now = wsvc.db_now(s)
    return [_out(s, w, now) for w in s.scalars(select(m.Worker).order_by(m.Worker.name))]


@router.post("", status_code=201)
def add_server(sc: ServerCfg, request: Request, user: CurrentUser = Depends(require_role(Role.administrator)),
               s: Session = Depends(get_session)):
    """Добавить сервер в реестр (без задания): адрес, SSH, каталог хранения, потоки. Токен регистрации выдаётся один раз
    (если сервер уже зарегистрирован — настройки обновляются, токен не выдаётся)."""
    from lc_coordinator.services import jobs as jobsvc

    w, tok = jobsvc.register_server(s, sc, user, ip_of(request))
    s.commit()
    return {"worker_id": str(w.id), "name": w.name, "enrollment_token": tok}


@router.get("/{worker_id}")
def get_worker(worker_id: uuid.UUID, user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    return _out(s, w, wsvc.db_now(s))


@router.patch("/{worker_id}")
def patch_worker(worker_id: uuid.UUID, req: WorkerPatch, request: Request, user: CurrentUser = Depends(operator),
                 s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    wsvc.patch_worker(s, w, user=user, ip=ip_of(request), **req.model_dump(exclude_none=True))
    s.commit()
    return _out(s, w, wsvc.db_now(s))


@router.get("/{worker_id}/metrics")
def worker_metrics(worker_id: uuid.UUID, since: datetime | None = None, limit: int = Query(200, ge=1, le=5000),
                   user: CurrentUser = Depends(viewer), s: Session = Depends(get_session)):
    q = select(m.WorkerMetric).where(m.WorkerMetric.worker_id == worker_id)
    if since:
        q = q.where(m.WorkerMetric.ts >= since)
    rows = s.scalars(q.order_by(m.WorkerMetric.id.desc()).limit(limit)).all()
    cols = [c.name for c in m.WorkerMetric.__table__.columns if c.name not in ("worker_id",)]
    return [{c: getattr(r, c) for c in cols} for r in reversed(rows)]


# ------------------------------------------------------------- администрирование серверов (SSH, токены)

admin = require_role(Role.administrator)


def _target(w: m.Worker):
    from lc_coordinator.ssh.gateway import SshTarget

    return SshTarget(host=w.host, port=w.ssh_port, user=w.ssh_user or "",
                     key_ref=w.ssh_key_ref if w.auth_method == "key" else None,
                     password_ref=w.ssh_key_ref if w.auth_method == "password_ref" else None, name=w.name)


@router.post("/{worker_id}/check")
async def check_worker(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(admin),
                       s: Session = Depends(get_session)):
    """Проверка доступности сервера по SSH (серверная часть координатора)."""
    from lc_coordinator.ssh import deploy

    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    res = await deploy.check_reachable(request.app.state.ssh_connector, _target(w))
    alertsvc.set_unreachable(s, w, not res.ok, res.error or "")
    audit(s, user=user, action="worker.check", target_type="worker", target_id=w.id, ip=ip_of(request),
          details={"ok": res.ok})
    s.commit()
    return {"ok": res.ok, "error": res.error, "latency_ms": res.latency_ms}


@router.post("/{worker_id}/rotate-token")
def rotate_token(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(admin),
                 s: Session = Depends(get_session)):
    """Ротация токена агента: старый отзывается, выдаётся новый одноразовый токен регистрации (показывается один раз)."""
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    w.token_hash = None
    token = issue_enrollment_token(s, w)
    audit(s, user=user, action="worker.rotate_token", target_type="worker", target_id=w.id, ip=ip_of(request))
    emit_event(s, op="worker.rotate_token", worker_id=w.id, message=f"токен агента {w.name} отозван, выдан токен регистрации")
    s.commit()
    return {"enrollment_token": token}


@router.post("/{worker_id}/deploy")
async def deploy_agent(worker_id: uuid.UUID, request: Request, wait_s: float = Query(60.0, ge=0, le=300),
                       user: CurrentUser = Depends(admin), s: Session = Depends(get_session)):
    """Установка/обновление агента по SSH: пакет агента собирается из кода координатора (тот же, что у самообновления).

    После запуска ждёт регистрацию и первый heartbeat агента (до `wait_s` секунд) и сообщает `registered`."""
    import asyncio
    from pathlib import Path

    from lc_common import bundle as agent_bundle
    from lc_coordinator.ssh import deploy
    from lc_coordinator.services import rollout

    st = request.app.state.settings
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    if not st.public_url:
        raise HTTPException(409, "не настроен LC_PUBLIC_URL (адрес координатора для агентов)")
    data, build, _ = rollout.package()
    try:
        ca_pem = Path(st.agent_ca_file).read_text(encoding="utf-8") if st.agent_ca_file else None
    except OSError as e:
        raise HTTPException(409, f"не удалось прочитать сертификат УЦ LC_AGENT_CA_FILE ({type(e).__name__})") from None
    reqs = list(agent_bundle.AGENT_REQUIREMENTS)
    uses_repl = any(((j.config.get("job", {}) or {}).get("replication") or {}).get("enabled")
                    for j in s.scalars(select(m.Job).join(m.JobWorker, m.JobWorker.job_id == m.Job.id)
                                       .where(m.JobWorker.worker_id == w.id, m.Job.state.in_(("created", "running", "paused")))))
    if uses_repl:
        reqs += list(agent_bundle.OPTIONAL_REQUIREMENTS["replication"])
    token = issue_enrollment_token(s, w) if not w.token_hash else None
    started = wsvc.db_now(s)
    s.commit()
    res = await deploy.install_or_update_agent(
        request.app.state.ssh_connector, _target(w), bundle=data, build_id=build, coordinator_url=st.public_url,
        agent_name=w.name, storage_path=w.storage_path, enroll_token=token, ca_pem=ca_pem, requirements=tuple(reqs))
    registered = False
    if res.ok and wait_s:
        end = asyncio.get_running_loop().time() + wait_s
        while asyncio.get_running_loop().time() < end:
            s.expire_all()
            w2 = s.get(m.Worker, worker_id)
            registered = bool(w2 and w2.last_heartbeat_at and w2.last_heartbeat_at > started and w2.status == "online")
            s.rollback()
            if registered:
                break
            await asyncio.sleep(1.0)
    audit(s, user=user, action="worker.deploy", target_type="worker", target_id=w.id, ip=ip_of(request),
          details={"ok": res.ok, "steps": res.steps, "error": res.error, "build": build, "mode": res.mode,
                   "registered": registered})
    emit_event(s, level="INFO" if res.ok else "ERROR", op="worker.deploy", worker_id=w.id,
               result="ok" if res.ok else "failed", message=f"установка агента на {w.name}: " +
               (f"{res.mode}, сборка {build}" if res.ok else (res.error or "ошибка")))
    s.commit()
    return {"ok": res.ok, "steps": res.steps, "error": res.error, "build_id": build, "mode": res.mode,
            "registered": registered}


@router.get("/{worker_id}/bootstrap")
def bootstrap_agent(worker_id: uuid.UUID, request: Request, coordinator_url: str | None = None,
                    coordinator_ip: str | None = None, use_ca: int = 1,
                    authorization: str | None = Header(None), s: Session = Depends(get_session)):
    """Самостоятельная установка агента с удалённого сервера (без входящего SSH). Авторизация — одноразовый токен регистрации."""
    from pathlib import Path

    from lc_common import bundle as agent_bundle
    from lc_coordinator.services import rollout
    from lc_coordinator.ssh import deploy, onboard as ob

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "нужен одноразовый токен регистрации")
    token = authorization[7:].strip()
    w = s.get(m.Worker, worker_id)
    if not w or not w.enroll_token_hash or not hmac.compare_digest(w.enroll_token_hash, sha256_hex(token)):
        raise HTTPException(401, "неверный или уже использованный токен регистрации")
    st = request.app.state.settings
    url = (coordinator_url or st.public_url or "").strip().rstrip("/")
    cu = urlparse(url)
    if cu.scheme not in ("http", "https") or not cu.hostname or any(c in url for c in "\n\r'\"\\"):
        raise HTTPException(422, "некорректный адрес координатора")
    ip = (coordinator_ip or "").strip() or None
    if ip and not ob.IP_RE.match(ip):
        raise HTTPException(422, "некорректный IP координатора")
    data, build, _ = rollout.package()
    try:
        ca_pem = Path(st.agent_ca_file).read_text(encoding="utf-8") if (use_ca and st.agent_ca_file) else None
    except OSError as e:
        raise HTTPException(409, f"не удалось прочитать сертификат УЦ LC_AGENT_CA_FILE ({type(e).__name__})") from None
    script = deploy.bootstrap_script(
        bundle=data, build_id=build, coordinator_url=url, agent_name=w.name, enroll_token=token,
        ca_pem=ca_pem, requirements=tuple(agent_bundle.AGENT_REQUIREMENTS), coordinator_ip=ip)
    return Response(content=script, media_type="text/x-shellscript; charset=utf-8",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
