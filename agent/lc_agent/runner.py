"""Рабочий цикл агента (разделы 5.2, 6, 13).

Циклы: heartbeat (ресурсы/метрики/команды/желаемая конфигурация), lease (предзапрос следующего блока),
chunk (проверки с N потоками), flush (идемпотентная отправка результатов и продление аренды).
Загрузки идут в фоне и не блокируют проверки. Контрольная точка блока никогда не уходит дальше ID с
незавершённой загрузкой — после сбоя такие материалы будут обработаны заново.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import traceback
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

from lc_agent import dedup, reconcile, replicator, staging, sysmetrics, updater
from lc_agent.checker import CheckCfg, CheckOutcome, DownloadPlan, check_id
from lc_agent.client import AuthError, CoordinatorClient, CoordinatorError, StaleLeaseError, Unavailable
from lc_agent.config import AgentConfig
from lc_agent import downloader as _dl
from lc_agent.downloader import Cancelled, DiskLow, DownloadError, download, remove_item_dir, write_metadata
from lc_agent.journal import Journal
from lc_agent.queues import WorkQueue
from lc_agent.ratelimit import DynamicLimiter, Limiters
from lc_common import bundle
from lc_common.logging import get_logger
from lc_common.progress import EwmaRate
from lc_common.schemas import (
    ActiveDownload, CompleteReq, FailReq, HeartbeatReq, HeartbeatResp, ItemResult, LeasedChunk, ProgressReq, RegisterReq,
    HeldItem, ReconcileReq, ReplicaFile, ReplicaItem, ReplicasReq,
)
from lc_common.tracing import Span, SpanBuffer, format_traceparent, new_span_id

MAX_CHUNKS = 2          # текущий + предзапрошенный


class Stats:
    def __init__(self) -> None:
        self.checked = self.found = self.http_requests = self.retries = self.final_errors = 0
        self.status: Counter[str] = Counter()
        self.bytes_dl = 0
        self.check_ms_sum = self.dl_s_sum = 0.0
        self.check_n = self.dl_n = 0
        self.win: deque[tuple[float, str]] = deque()
        self.ids_rate = EwmaRate(0.4)
        self._ids_mark, self._ids_t = 0, time.monotonic()
        self.dl_rate = EwmaRate(0.4)
        self._dl_mark, self._dl_t = 0, time.monotonic()

    def add_statuses(self, statuses: list[int | None]) -> None:
        now = time.monotonic()
        for s in statuses:
            self.http_requests += 1
            self.status["error" if s is None else str(s)] += 1
            cls = "429" if s == 429 else ("err" if s is None or s >= 500 else "ok")
            self.win.append((now, cls))

    def window(self, span: float = 30.0) -> tuple[int, int, int]:
        now = time.monotonic()
        while self.win and now - self.win[0][0] > span:
            self.win.popleft()
        n = len(self.win)
        e = sum(1 for _, c in self.win if c != "ok")
        r = sum(1 for _, c in self.win if c == "429")
        return n, e, r

    def tick(self) -> None:
        now = time.monotonic()
        self.ids_rate.update(self.checked - self._ids_mark, now - self._ids_t)
        self._ids_mark, self._ids_t = self.checked, now
        self.dl_rate.update(self.bytes_dl - self._dl_mark, now - self._dl_t)
        self._dl_mark, self._dl_t = self.bytes_dl, now


@dataclass
class ChunkCtx:
    chunk: LeasedChunk
    processed_upto: int = 0
    pending_dl: set[int] = field(default_factory=set)
    outbox: list[ItemResult] = field(default_factory=list)
    check_done: bool = False
    started: bool = False        # фаза проверок начата (иначе блок только предзапрошен)
    lost: bool = False
    leased_mono: float = field(default_factory=time.monotonic)
    last_contact: float = field(default_factory=time.monotonic)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    dl_tasks: set = field(default_factory=set)       # устарело: загрузки идут через очередь WorkQueue
    dl_inflight: int = 0                              # загрузки блока в очереди или в работе
    fin_task: asyncio.Task | None = None
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # отправки результатов блока строго по очереди
    chunk_span: Span | None = None                    # спан агента на весь блок (трассировка)

    @property
    def downloads_running(self) -> bool:
        return self.dl_inflight > 0

    @property
    def traceparent(self) -> str | None:
        sp = self.chunk_span
        return format_traceparent(sp.trace_id, sp.span_id) if sp else None

    @property
    def remaining_checks(self) -> int:
        return 0 if self.check_done else max(0, self.chunk.range_end + 1 - self.processed_upto)

    def __post_init__(self) -> None:
        self.processed_upto = self.chunk.next_id

    @property
    def checkpoint(self) -> int:
        base = self.processed_upto
        if self.pending_dl:
            base = min(base, min(self.pending_dl))
        return max(self.chunk.next_id, min(base, self.chunk.range_end + 1))

    @property
    def ids(self) -> list[int]:
        ch = self.chunk
        skip = set(ch.done_ids or ())       # уже подтверждено прежним владельцем блока
        if ch.retry_ids:
            return [i for i in ch.retry_ids if i >= ch.next_id and i not in skip]
        return [i for i in range(ch.next_id, ch.range_end + 1) if i not in skip]


class AgentRunner:
    def __init__(self, cfg: AgentConfig, client: CoordinatorClient, http: httpx.AsyncClient | None = None,
                 sleep=asyncio.sleep):
        self.cfg, self.client, self.sleep = cfg, client, sleep
        self.http = http or httpx.AsyncClient(limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
                                              timeout=30.0)
        self.log = get_logger(component="agent", worker_id=cfg.name)
        self.stats = Stats()
        self.limiters = Limiters.create(2.0, 2.0, 8)
        self.threads = DynamicLimiter(1)
        self.dl_queue = WorkQueue()          # очередь загрузок (отдельная от проверок)
        self.dl_threads = 2
        self.repl_queue = WorkQueue()        # очередь репликации в объектное хранилище
        self.repl_store = None
        self.repl_cfg: dict | None = None
        self.repl_error: str | None = None
        self.dedup_mode = "link"
        self.spans = SpanBuffer()
        self.build_id = bundle.local_build_id()
        self.update_state: str | None = None
        self.updating = False
        self.failed_builds: set[str] = set()
        self.exec_fn = None                  # подмена перезапуска процесса (тесты)
        self._boot_confirmed = False
        self._settled: set[tuple[int, int]] = set()      # материалы, подтверждённые за этим сервером (повторно не сверяются)
        self.check_cfg = CheckCfg()
        self.desired: dict = {}
        self.config_version = -1
        self.storage: Path = cfg.storage_path or Path(".")
        self.min_free_gb = 0.0
        self.ctxs: list[ChunkCtx] = []
        self.queue: asyncio.Queue[ChunkCtx] = asyncio.Queue()
        self.cancelling = False
        self.disabled = False
        self.stopping = False
        self._stop = asyncio.Event()
        self.active_dl: dict[int, dict] = {}
        self._prev_sys: sysmetrics.SysSample | None = None
        self._rr = 0
        self.journal = Journal(cfg.state_dir / "journal.db")
        self.heartbeat_interval = 5.0
        self.lease_denied: str | None = None
        self._tasks: list[asyncio.Task] = []
        self.processed_chunks: list[int] = []
        self.hb_ok = False
        self.free_fn = None          # подмена измерения свободного места (тесты отказов)
        self.argv: list[str] = []    # аргументы запуска (для перезапуска после обновления)

    # ------------------------------------------------------------------ старт/остановка

    async def start(self) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.failed_builds = staging.failed_builds(self.cfg.state_dir)
        try:
            self.storage.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.log.error("не удалось создать каталог хранения", op="start", error_code=type(e).__name__)
        await self._ensure_registered()
        try:
            await self._heartbeat_once()
        except CoordinatorError as e:
            self.log.warning("первый heartbeat не удался", op="heartbeat", result="error", error_code=str(e)[:80])
        self._tasks = [asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
                       asyncio.create_task(self._lease_loop(), name="lease"),
                       asyncio.create_task(self._chunk_loop(), name="chunks"),
                       asyncio.create_task(self._flush_loop(), name="flush"),
                       asyncio.create_task(self._reconcile_loop(), name="reconcile")]
        # незавершённые загрузки из журнала продолжаются, когда блок с этим ID выдан снова (при eager-докачке файл мог
        # бы появиться на сервере, пока тот же ID скачал другой — дубль)

    async def run(self) -> None:
        await self.start()
        await self._stop.wait()
        await self.shutdown()

    def request_stop(self) -> None:
        self.stopping = True
        self._cancel_all()
        self._stop.set()

    async def shutdown(self, timeout: float = 30.0) -> None:
        """Корректная остановка: активные операции прерываются, контрольные точки отправляются."""
        self.stopping = True
        self._cancel_all()
        deadline = time.monotonic() + timeout
        while self.ctxs and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.http.aclose()
        await self.client.aclose()
        self.journal.close()

    # ------------------------------------------------------------------ регистрация

    @property
    def _state_file(self) -> Path:
        return self.cfg.state_dir / "state.json"

    async def _ensure_registered(self) -> None:
        if self._state_file.exists():
            try:
                st = json.loads(self._state_file.read_text(encoding="utf-8"))
                if st.get("name") == self.cfg.name and st.get("coordinator") == self.cfg.coordinator_url:
                    self.client.token, self.client.worker_id = st["token"], st["worker_id"]
                    self.client.signing_key = bytes.fromhex(st["signing_key"]) if st.get("signing_key") else None
                    return
            except (OSError, ValueError, KeyError):
                pass
        if not self.cfg.enroll_token:
            raise AuthError("нет токена агента и токена регистрации")
        resp = await self.client.register(RegisterReq(
            name=self.cfg.name, enrollment_token=self.cfg.enroll_token, agent_version=self.cfg.agent_version,
            resources=sysmetrics.collect(self.storage).to_dict()))
        self.heartbeat_interval = float(resp.heartbeat_interval)
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"name": self.cfg.name, "coordinator": self.cfg.coordinator_url,
                                   "worker_id": resp.worker_id, "token": resp.token,
                                   "signing_key": resp.signing_key}), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self._state_file)
        self.log.info("агент зарегистрирован", op="register", result="ok")

    # ------------------------------------------------------------------ heartbeat

    def _metrics(self) -> dict:
        self.stats.tick()
        n, e, r = self.stats.window()
        s = self.stats
        oldest = 0.0
        if self.ctxs:
            oldest = max(time.monotonic() - c.leased_mono for c in self.ctxs)
        return {
            "ids_per_s": s.ids_rate.value, "http_requests": s.http_requests, "http_status": dict(s.status),
            "found": s.found, "download_bps": s.dl_rate.value,
            "avg_check_ms": (s.check_ms_sum / s.check_n) if s.check_n else None,
            "avg_download_s": (s.dl_s_sum / s.dl_n) if s.dl_n else None,
            "queue_size": sum(len(c.ids) for c in self.ctxs) if self.ctxs else 0,
            "retries": s.retries, "final_errors": s.final_errors, "oldest_queue_age_s": oldest,
            "window_requests": n, "window_errors": e, "window_429": r, "threads_total": self.threads.limit,
            "bytes_downloaded": s.bytes_dl,
            # раздельные очереди проверки и загрузки (раздел 24)
            "check_queue_size": sum(c.remaining_checks for c in self.ctxs),
            "download_queue_size": self.dl_queue.qsize(), "download_queue_oldest_s": self.dl_queue.oldest_age(),
            "download_threads": self.dl_threads,
            "replication_queue_size": self.repl_queue.qsize() + self.repl_queue.inflight,
            "bandwidth_bps": self.limiters.bandwidth.rate, "build_id": self.build_id,
        }

    def _active_downloads(self) -> list[ActiveDownload]:
        now = time.monotonic()
        out = []
        for item_id, d in self.active_dl.items():
            dt = max(1e-6, now - d["t"])
            speed = max(0.0, (d["done"] - d["done0"]) / dt) if dt > 0.5 else d.get("speed", 0.0)
            if dt > 2.0:
                d["t"], d["done0"], d["speed"] = now, d["done"], speed
            out.append(ActiveDownload(item_id=item_id, title=d["title"], bytes_done=d["done"], bytes_total=d["total"],
                                      speed_bps=speed))
        return out

    async def _heartbeat_once(self) -> HeartbeatResp:
        sysm = sysmetrics.collect(self.storage, self._prev_sys)
        self._prev_sys = sysm
        cur = None
        live = [c for c in self.ctxs if not c.lost]
        if live:
            self._rr = (self._rr + 1) % len(live)
            cur = live[self._rr].chunk.chunk_id
        req = HeartbeatReq(
            agent_version=self.cfg.agent_version, resources=sysm.to_dict(), metrics=self._metrics(),
            active_checks=self.threads.active, active_downloads=self._active_downloads(),
            current_chunk_id=cur, config_version=self.config_version, build_id=self.build_id,
            update_state=self.update_state, addr=sysmetrics.own_address(self.cfg.coordinator_url))
        resp = await self.client.heartbeat(req)
        self.hb_ok = True
        if not self._boot_confirmed:
            self._boot_confirmed = True
            if staging.mark_boot_ok(self.cfg.state_dir):
                self.log.info("обновлённая сборка подтверждена", op="update", result="confirmed", build=self.build_id)
        self.heartbeat_interval = float(resp.heartbeat_interval)
        if resp.desired and resp.config_version != self.config_version:
            await self._apply_desired(resp.desired)
            self.config_version = resp.config_version
        elif resp.desired:
            self.desired["job_state"] = resp.desired.get("job_state")
        offer = (resp.desired or {}).get("update")
        if offer and not self.updating and offer.get("build") != self.build_id and offer.get("build") not in self.failed_builds:
            self.updating = True
            self._tasks.append(asyncio.create_task(self._self_update(offer), name="update"))
        self.disabled = "disabled" in resp.commands or bool(self.desired.get("disabled"))
        for cmd in resp.commands:
            self._handle_command(cmd)
        if (self.desired.get("job_state") or "") in ("pausing", "paused"):
            self._release_unstarted()   # мягкая пауза: нетронутые (предзапрошенные) блоки возвращаются сразу
        return resp

    def _release_unstarted(self) -> None:
        for c in self.ctxs:
            if not c.started and not c.check_done and not c.lost and not c.cancel.is_set():
                c.cancel.set()
                c.check_done = True      # проверки не начинались: ждать нечего, финализатор вернёт блок
                c.changed.set()

    async def _heartbeat_loop(self) -> None:
        while not self.stopping:
            try:
                await self._heartbeat_once()
            except AuthError:
                self.log.error("токен агента отклонён", op="heartbeat", result="auth_error")
                self.request_stop()
                return
            except (CoordinatorError, httpx.HTTPError) as e:
                self.hb_ok = False
                self.log.warning("heartbeat не удался", op="heartbeat", result="error", error_code=type(e).__name__)
            await self.sleep(self.cfg.heartbeat_override or self.heartbeat_interval)

    def _handle_command(self, cmd: str) -> None:
        if cmd == "cancel":
            self._cancel_all()
        elif cmd == "disabled":
            self.disabled = True
        elif cmd.startswith("drop_chunk:"):
            try:
                cid = int(cmd.split(":", 1)[1])
            except ValueError:
                return
            for c in self.ctxs:
                if c.chunk.chunk_id == cid:
                    self._mark_lost(c)

    def _cancel_all(self) -> None:
        self.cancelling = True
        for c in self.ctxs:
            c.cancel.set()
            c.changed.set()

    def _mark_lost(self, c: ChunkCtx) -> None:
        c.lost = True
        c.cancel.set()
        c.changed.set()
        self.log.warning("аренда блока потеряна, работа отброшена", op="lease", chunk_id=c.chunk.chunk_id,
                         result="lost")

    async def _apply_desired(self, d: dict) -> None:
        """Применяется на лету, без остановки задания (потоки, лимиты, таймауты)."""
        self.desired = dict(d)
        t = max(1, int(d.get("threads") or 1))
        await self.threads.set_limit(t)
        self.dl_threads = max(1, int(d.get("download_threads") or min(t, max(2, t // 2))))
        await self._resize_dl_workers(self.dl_threads)
        self.dedup_mode = d.get("dedup_mode") or "link"
        await self.limiters.conns.set_limit(int(d.get("max_connections") or max(8, t * 2)))
        self.limiters.apply_desired(d)
        self.check_cfg = CheckCfg.from_desired(d)
        if d.get("storage_path") and self.cfg.storage_path is None:
            self.storage = Path(d["storage_path"])
            try:
                self.storage.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        self.min_free_gb = float(d.get("min_free_space_gb") or 0.0)
        self.disabled = bool(d.get("disabled"))
        await self._apply_replication(d.get("replication"))
        self.log.info("конфигурация применена", op="config", result="ok", threads=t)

    # ------------------------------------------------------------------ аренда блоков

    async def _lease_loop(self) -> None:
        while not self.stopping:
            if (self.cancelling or self.disabled or self.updating
                    or len([c for c in self.ctxs if not c.lost]) >= MAX_CHUNKS):
                await self.sleep(0.2)
                continue
            try:
                chunk, denied = await self.client.lease()
            except AuthError:
                self.request_stop()
                return
            except (CoordinatorError, httpx.HTTPError):
                await self.sleep(self.cfg.poll_idle_s)
                continue
            self.lease_denied = denied
            if chunk is None:
                await self.sleep(self.cfg.poll_idle_s * (2.5 if denied else 1))
                continue
            if chunk.desired and chunk.desired.get("threads") and not self.desired:
                await self._apply_desired(chunk.desired)
            ctx = ChunkCtx(chunk)
            if chunk.trace_id:     # корневой спан (аренда) создал координатор: его id = trace_id[:16]
                ctx.chunk_span = Span(chunk.trace_id, "agent.chunk", "agent:" + self.cfg.name,
                                      parent_id=chunk.trace_id[:16],
                                      attrs={"chunk_id": chunk.chunk_id, "attempt": chunk.attempt,
                                             "ids": chunk.range_end - chunk.range_start + 1})
            self.ctxs.append(ctx)
            ctx.fin_task = asyncio.create_task(self._finalizer(ctx))
            await self.queue.put(ctx)
            self.log.info("получен блок", op="lease", chunk_id=chunk.chunk_id, job_id=chunk.job_id, result="ok")

    async def _chunk_loop(self) -> None:
        while not self.stopping:
            ctx = await self.queue.get()
            if ctx.lost or ctx.cancel.is_set():
                ctx.check_done = True
                ctx.changed.set()
                continue
            try:
                await self._process_chunk(ctx)
            except Exception as e:  # noqa: BLE001 — падение блока не должно убивать агента
                where = " | ".join(x.strip() for x in traceback.format_exc().strip().splitlines()[-4:])[:700]   # где именно упало
                self.log.error(f"ошибка обработки блока: {e}; {where}", op="chunk", chunk_id=ctx.chunk.chunk_id,
                               result="error", error_code=type(e).__name__)
                ctx.check_done = True
                ctx.cancel.set()
                ctx.changed.set()

    # ------------------------------------------------------------------ обработка блока

    async def _process_chunk(self, ctx: ChunkCtx) -> None:
        ids = ctx.ids
        # пачка не меньше удвоенного числа потоков: иначе барьер между пачками оставляет потоки без работы
        B = max(self.cfg.batch_size, 2 * self.threads.limit)
        ctx.started = True
        try:
            for k in range(0, len(ids), B):
                if ctx.cancel.is_set() or ctx.lost or self.stopping:
                    return
                batch = ids[k:k + B]
                wall, t0 = time.time(), time.perf_counter()
                outcomes = await asyncio.gather(*(self._check_one(i) for i in batch))
                for oc in outcomes:
                    await self._absorb(ctx, oc)
                self._span(ctx, "agent.check_batch", wall, t0, ids=len(batch),
                           found=sum(1 for oc in outcomes if oc.result.title is not None))
                ctx.processed_upto = batch[-1] + 1
                await self._flush(ctx)
            ctx.processed_upto = ctx.chunk.range_end + 1
        finally:
            ctx.check_done = True      # фаза проверок закончена (штатно или прервана)
            ctx.changed.set()

    async def _check_one(self, i: int) -> CheckOutcome:
        async with self.threads:
            t0 = time.monotonic()
            oc = await check_id(self.http, i, self.check_cfg, self.limiters, sleep=self.sleep)
        st = self.stats
        st.checked += 1
        st.check_n += 1
        st.check_ms_sum += (time.monotonic() - t0) * 1000
        st.add_statuses(oc.statuses)
        st.retries += oc.retries
        r = oc.result
        if r.title is not None:
            st.found += 1
        if r.status == "failed":
            st.final_errors += 1
        return oc

    def _span(self, ctx: ChunkCtx, name: str, wall: float, t0: float, status: str = "ok", **attrs) -> None:
        """Дочерний спан блока (трассировка); без trace_id у аренды ничего не делает."""
        cs = ctx.chunk_span
        if cs is None:
            return
        sp = Span(cs.trace_id, name, "agent:" + self.cfg.name, parent_id=cs.span_id, start=wall, attrs=attrs)
        sp.duration_ms, sp.status = round((time.perf_counter() - t0) * 1000, 3), status
        self.spans.add(sp)

    async def _absorb(self, ctx: ChunkCtx, oc: CheckOutcome) -> None:
        r = oc.result
        if r.title is not None and oc.plan is None:   # найден, но не скачивается: сохраняем метаданные
            try:
                write_metadata(self.storage, r.external_id, {
                    "title": r.title, "source_url": r.source_url, "discovered_at": r.discovered_at.isoformat() if r.discovered_at else None,
                    "status": r.status, "reason": r.reason_code, "extra": r.extra})
            except OSError as e:
                self.log.warning("не удалось записать metadata.json", op="metadata", item_id=r.external_id,
                                 error_code=type(e).__name__)
        ctx.outbox.append(r)
        if oc.plan is not None:
            ctx.pending_dl.add(r.external_id)
            ctx.dl_inflight += 1
            await self.dl_queue.put((ctx, oc))        # отдельная очередь загрузок: проверки не ждут скачивания

    # ------------------------------------------------------------------ очередь загрузок (отдельный пул рабочих)

    async def _resize_dl_workers(self, n: int) -> None:
        """Число рабочих очереди загрузок меняется на лету: лишних останавливают метки в начале очереди."""
        q = self.dl_queue
        effective = q.workers - getattr(self, "_dl_stops", 0)
        if n > effective:
            for _ in range(n - effective):
                self._tasks.append(asyncio.create_task(self._dl_worker(), name="download"))
                q.workers += 1
        elif n < effective:
            for _ in range(effective - n):
                self._dl_stops = getattr(self, "_dl_stops", 0) + 1
                await q.put_front(None)

    async def _dl_worker(self) -> None:
        q = self.dl_queue
        try:
            while True:
                t_enq, item = await q.get()
                if item is None:
                    self._dl_stops = max(0, getattr(self, "_dl_stops", 0) - 1)
                    return
                ctx, oc = item
                q.inflight += 1
                try:
                    if not (ctx.cancel.is_set() or ctx.lost):
                        await self._run_download(ctx, oc, time.monotonic() - t_enq)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — падение загрузки не должно останавливать рабочего
                    self.log.error("сбой рабочего очереди загрузок", op="download", error_code=type(e).__name__)
                finally:
                    q.inflight -= 1
                    ctx.dl_inflight -= 1
                    ctx.changed.set()
        finally:
            q.workers -= 1

    async def _run_download(self, ctx: ChunkCtx, oc: CheckOutcome, waited_s: float) -> None:
        plan: DownloadPlan = oc.plan  # type: ignore[assignment]
        r = oc.result
        i = r.external_id
        meta = {"source_url": r.source_url, "discovered_at": r.discovered_at.isoformat() if r.discovered_at else None,
                "extra": r.extra, "job_id": ctx.chunk.job_id}
        wall, p0, status, size = time.time(), time.perf_counter(), "ok", 0
        try:
            now = time.monotonic()
            self.active_dl[i] = {"title": plan.title, "done": 0, "total": plan.size, "t": now, "done0": 0, "speed": 0.0}
            ctx.outbox.append(r.model_copy(update={"status": "downloading", "bytes_done": 0, "download_attempt": 1}))

            def prog(done: int, total: int | None) -> None:
                d = self.active_dl.get(i)
                if d:
                    d["done"], d["total"] = done, total

            t0 = time.monotonic()
            res = await download(plan, self.storage, meta, client=self.http, limiters=self.limiters, cfg=self.check_cfg,
                                 min_free_gb=self.min_free_gb, server=self.cfg.name, on_progress=prog,
                                 cancel=ctx.cancel, journal=self.journal, sleep=self.sleep,
                                 free_fn=self.free_fn or _dl._free)
            self.stats.bytes_dl += res.size
            self.stats.dl_n += 1
            self.stats.dl_s_sum += time.monotonic() - t0
            size = res.size
            extra = dict(r.extra or {})
            try:        # дедупликация по SHA-256 (раздел 24)
                ded = await dedup.apply_local(self.journal, self.storage, res.path, res.sha256, res.size, self.dedup_mode)
                if ded:
                    extra["dedup"] = ded
            except OSError as e:
                self.log.warning("дедупликация не выполнена", op="dedup", item_id=i, error_code=type(e).__name__)
            ctx.outbox.append(r.model_copy(update={
                "status": "completed", "reason_code": None, "size": res.size, "mime": res.mime, "checksum": res.sha256,
                "local_path": str(res.path), "downloaded_at": datetime.now(timezone.utc), "download_attempt": 1,
                "bytes_done": res.size, "extra": extra or None}))
            ctx.pending_dl.discard(i)
        except Cancelled:
            status = "cancelled"                    # блок будет возвращён с контрольной точкой до этого ID
        except DiskLow:
            status = "disk_low"
            ctx.outbox.append(r.model_copy(update={"status": "retry_wait", "reason_code": "disk_low"}))
            ctx.pending_dl.discard(i)
        except DownloadError as e:
            status = "error"
            self.stats.final_errors += 1
            ctx.outbox.append(r.model_copy(update={"status": "failed", "reason_code": f"download_{e.code}"}))
            ctx.pending_dl.discard(i)
        except Exception as e:  # noqa: BLE001
            status = "error"
            self.stats.final_errors += 1
            ctx.outbox.append(r.model_copy(update={"status": "failed", "reason_code": "download_error"}))
            self.log.error("сбой загрузки", op="download", item_id=i, error_code=type(e).__name__)
            ctx.pending_dl.discard(i)
        finally:
            self.active_dl.pop(i, None)
            self._span(ctx, "agent.download", wall, p0, "error" if status == "error" else "ok", item_id=i,
                       result=status, bytes=size, queue_wait_ms=round(waited_s * 1000))
            ctx.changed.set()

    # ------------------------------------------------------------------ отправка результатов

    async def _flush(self, ctx: ChunkCtx, force: bool = False) -> None:
        """Идемпотентная отправка накопленных результатов и контрольной точки (заодно продлевает аренду)."""
        if ctx.lost:
            return
        async with ctx.flush_lock:      # без блокировки параллельные отправки удаляли бы чужие элементы
            sent_any = False
            while ctx.outbox or (force and not sent_any):
                batch = list(ctx.outbox[:200])
                spans = self._take_spans(ctx)
                req = ProgressReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt, next_id=ctx.checkpoint,
                                  items=batch, spans=spans)
                try:
                    resp = await self.client.progress(req, traceparent=ctx.traceparent)
                except StaleLeaseError:
                    self._mark_lost(ctx)
                    return
                except (Unavailable, CoordinatorError) as e:
                    for sp in spans:
                        self.spans.add(sp.model_dump())
                    self.log.warning("progress не доставлен", op="progress", chunk_id=ctx.chunk.chunk_id,
                                     result="retry", error_code=type(e).__name__)
                    return
                del ctx.outbox[:len(batch)]     # новые элементы дописываются только в конец
                self._drop_duplicates(resp.get("duplicates") or [])
                self._apply_dedup_refs(resp.get("dedup") or [])
                for it in batch:                # подтверждённые материалы -> репликация в объектное хранилище
                    if it.status == "completed" and it.local_path:
                        await self._enqueue_replication(ctx.chunk.job_id, it.external_id)
                ctx.last_contact = time.monotonic()
                sent_any = True

    def _take_spans(self, ctx: ChunkCtx) -> list:
        from lc_common.schemas import SpanIn

        if ctx.chunk_span is None:
            return []
        return [SpanIn.model_validate(sp) for sp in self.spans.drain(ctx.chunk_span.trace_id, 200)]

    def _apply_dedup_refs(self, entries: list[dict]) -> None:
        """Режим dedup=reference: копия, чей оригинал лежит на другом сервере, заменяется указателем."""
        if self.dedup_mode != "reference":
            return
        from lc_common.paths import item_dir

        for e in entries:
            try:
                freed = dedup.apply_reference(self.storage, item_dir(self.storage, int(e["external_id"])), e["of"])
                self.log.info("копия заменена указателем на оригинал", op="dedup", item_id=e["external_id"],
                              result="reference", freed=freed)
            except (OSError, KeyError, ValueError) as ex:
                self.log.warning("не удалось применить дедупликацию", op="dedup", error_code=type(ex).__name__)

    async def _reconcile_loop(self) -> None:
        """Сверка файлов на диске с реестром координатора: убирает копии, оставшиеся после гибели агента."""
        await self.sleep(self.cfg.reconcile_delay_s)
        while not self.stopping:
            try:
                await self._reconcile_once()
            except (CoordinatorError, httpx.HTTPError, OSError) as e:
                self.log.warning("сверка файлов не удалась", op="reconcile", error_code=type(e).__name__)
            try:
                dropped = await asyncio.to_thread(
                    reconcile.drop_stale_downloads, self.journal, self.storage, self.cfg.stale_part_s, self._item_is_mine, remove_item_dir)
                if dropped:
                    self.log.info("удалены недокачанные файлы без владельца", op="reconcile", result="stale_part_removed", count=len(dropped))
            except (OSError, ValueError) as e:
                self.log.warning("очистка недокачанных файлов не удалась", op="reconcile", error_code=type(e).__name__)
            await self.sleep(self.cfg.reconcile_interval_s)

    def _item_is_mine(self, item_id: int) -> bool:
        """ID сейчас в работе у этого агента: скачивается или входит в один из его действующих блоков."""
        return item_id in self.active_dl or any(not c.lost and c.chunk.range_start <= item_id <= c.chunk.range_end for c in self.ctxs)

    async def _reconcile_once(self) -> int:
        if not self.hb_ok:
            return 0
        held = [h for h in await asyncio.to_thread(reconcile.scan_completed, self.storage) if h not in self._settled]
        removed = 0
        for part in reconcile.batches(held):
            resp = await self.client.reconcile(ReconcileReq(items=[HeldItem(job_id=j, external_id=i) for j, i in part]))
            ids = [d["external_id"] for d in resp.get("duplicates", [])]
            self._settled.update((d["job_id"], d["external_id"]) for d in resp.get("settled", []))
            self._drop_duplicates(ids)
            removed += len(ids)
        if removed:
            self.log.warning("удалены копии, уже загруженные другим сервером", op="reconcile", result="removed", count=removed)
        return removed

    def _drop_duplicates(self, ids: list[int]) -> None:
        """Координатор сообщил, что эти ID уже загружены другим сервером: удаляем свою лишнюю копию."""
        for i in ids:
            try:
                n = remove_item_dir(self.storage, i)
                self.log.warning("удалена дублирующая копия", op="dedupe", item_id=i, result="removed" if n else "absent")
            except OSError as e:
                self.log.error("не удалось удалить дубль", op="dedupe", item_id=i, error_code=type(e).__name__)

    async def _flush_loop(self) -> None:
        while not self.stopping:
            await self.sleep(self.cfg.flush_interval_s)
            for ctx in list(self.ctxs):
                lease_s = max(3.0, (ctx.chunk.lease_expires_at - ctx.chunk.leased_at).total_seconds())
                due = time.monotonic() - ctx.last_contact > lease_s / 3
                if ctx.outbox or due:
                    await self._flush(ctx, force=due)

    async def _finalizer(self, ctx: ChunkCtx) -> None:
        """Ждёт конца проверок и загрузок блока, затем complete (или возвращает блок при отмене)."""
        try:
            while True:
                if ctx.lost:
                    return
                if ctx.cancel.is_set() and ctx.check_done and not ctx.downloads_running:
                    await self._release(ctx)
                    return
                if ctx.check_done and not ctx.pending_dl and not ctx.cancel.is_set():
                    break
                ctx.changed.clear()
                try:
                    await asyncio.wait_for(ctx.changed.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
            await self._flush(ctx, force=True)
            if ctx.lost:
                return
            if ctx.outbox:   # координатор недоступен: пробуем ещё, пока аренда не потеряна
                for _ in range(120):
                    await self.sleep(1.0)
                    await self._flush(ctx, force=True)
                    if ctx.lost or not ctx.outbox:
                        break
                if ctx.lost or ctx.outbox:
                    return
            try:
                if ctx.chunk_span is not None:
                    self.spans.add(ctx.chunk_span.finish())
                await self.client.complete(CompleteReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt,
                                                       spans=self._take_spans(ctx)), traceparent=ctx.traceparent)
                self.processed_chunks.append(ctx.chunk.chunk_id)
                self.log.info("блок завершён", op="complete", chunk_id=ctx.chunk.chunk_id, result="ok")
            except StaleLeaseError:
                self._mark_lost(ctx)
            except CoordinatorError as e:
                self.log.warning("complete не доставлен", op="complete", chunk_id=ctx.chunk.chunk_id,
                                 error_code=type(e).__name__)
        finally:
            if ctx in self.ctxs:
                self.ctxs.remove(ctx)
            if not self.ctxs and self.cancelling and not self.stopping:
                self.cancelling = False

    async def _release(self, ctx: ChunkCtx) -> None:
        """Остановка: отправить сделанное и вернуть блок с контрольной точкой (без штрафа)."""
        await self._flush(ctx)
        try:
            if ctx.chunk_span is not None:
                self.spans.add(ctx.chunk_span.finish("released"))
            await self.client.fail(FailReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt,
                                           error_code="cancelled", next_id=ctx.checkpoint, spans=self._take_spans(ctx)),
                                   traceparent=ctx.traceparent)
            self.log.info("блок возвращён с контрольной точкой", op="release", chunk_id=ctx.chunk.chunk_id, result="ok")
        except StaleLeaseError:
            self._mark_lost(ctx)
        except CoordinatorError as e:
            self.log.warning("release не доставлен (аренда истечёт сама)", op="release", error_code=type(e).__name__)

    # ------------------------------------------------------------------ репликация в объектное хранилище

    async def _apply_replication(self, cfg: dict | None) -> None:
        if cfg == self.repl_cfg:
            return
        self.repl_cfg, self.repl_store, self.repl_error = cfg, None, None
        if not cfg:
            return
        try:
            self.repl_store = await asyncio.to_thread(replicator.build_store, cfg)
        except replicator.ReplicationError as e:
            self.repl_error = str(e)
            self.log.error("репликация не настроена", op="replication", error_code="config", message=str(e)[:120])
            return
        want = max(1, int(cfg.get("max_concurrency") or 2))
        while self.repl_queue.workers < want:
            self.repl_queue.workers += 1
            self._tasks.append(asyncio.create_task(self._repl_worker(), name="replication"))
        for item_id, job_id, _path, attempts in self.journal.repl_pending():     # догнать то, что не успели до перезапуска
            await self.repl_queue.put((job_id, item_id, attempts))

    async def _enqueue_replication(self, job_id: int, item_id: int) -> None:
        if not self.repl_cfg:
            return
        self.journal.repl_put(item_id, job_id, str(self.storage))
        await self.repl_queue.put((job_id, item_id, 0))

    async def _repl_worker(self) -> None:
        q = self.repl_queue
        try:
            while True:
                _t, item = await q.get()
                if item is None:
                    return
                q.inflight += 1
                try:
                    await self._replicate_one(*item)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    self.log.error("сбой репликации", op="replication", error_code=type(e).__name__)
                finally:
                    q.inflight -= 1
        finally:
            q.workers -= 1

    async def _requeue_later(self, delay: float, item: tuple) -> None:
        await self.sleep(delay)
        await self.repl_queue.put(item)

    async def _replicate_one(self, job_id: int, item_id: int, attempts: int) -> None:
        store = self.repl_store
        if store is None:
            return
        files = await replicator.replicate_item(store, self.storage, item_id)
        if not files:                                       # каталог удалён (дубликат): реплицировать нечего
            self.journal.repl_set(item_id, "done")
            return
        req = ReplicasReq(items=[ReplicaItem(job_id=job_id, external_id=item_id, files=[ReplicaFile(**f) for f in files])])
        errors = [f for f in files if f.get("error")]
        try:
            await self.client.replicas(req)       # координатор учитывает файлы, известные ему (основной файл материала)
        except (CoordinatorError, httpx.HTTPError) as e:
            self.journal.repl_set(item_id, "pending", type(e).__name__, bump=True)
            self._tasks.append(asyncio.create_task(self._requeue_later(5.0, (job_id, item_id, attempts + 1))))
            return
        if errors and attempts < 4:
            self.journal.repl_set(item_id, "pending", errors[0]["error"][:120], bump=True)
            self._tasks.append(asyncio.create_task(self._requeue_later(min(60.0, 2.0 * 2 ** attempts),
                                                                       (job_id, item_id, attempts + 1))))
            return
        if errors:
            self.journal.repl_set(item_id, "failed", errors[0]["error"][:120])
            return
        self.journal.repl_set(item_id, "done")
        if self.repl_cfg and self.repl_cfg.get("delete_local"):
            self._delete_local_data(item_id)

    def _delete_local_data(self, item_id: int) -> None:
        """После подтверждённой репликации освободить место: данные удаляются, metadata.json остаётся."""
        from lc_common.paths import item_dir

        d = item_dir(self.storage, item_id)
        for p in d.iterdir():
            if p.is_file() and p.name != "metadata.json" and not p.name.endswith((".part", ".tmp")):
                p.unlink(missing_ok=True)
        _dl.write_json_atomic(d / "replicated.json", {"replicated_at": datetime.now(timezone.utc).isoformat()})

    # ------------------------------------------------------------------ самообновление

    async def _self_update(self, offer: dict) -> None:
        build = str(offer.get("build"))
        try:
            self.update_state = "draining"
            self._cancel_all()                       # блоки возвращаются с контрольными точками, без штрафа
            deadline = time.monotonic() + 120
            while self.ctxs and time.monotonic() < deadline and not self.stopping:
                await asyncio.sleep(0.2)
            self.update_state = "downloading"
            await updater.fetch_and_stage(self.client, offer, self.client.signing_key, self.cfg.state_dir, self.build_id)
            self.update_state = "staged"
            self.log.info("обновление подготовлено, перезапуск", op="update", result="staged", build=build)
            await self._restart_process()
        except updater.UpdateError as e:
            self._update_failed(build, e.code)
        except (CoordinatorError, httpx.HTTPError, OSError) as e:
            self._update_failed(build, type(e).__name__)

    def _update_failed(self, build: str, code: str) -> None:
        self.update_state = f"failed:{code}"
        self.failed_builds.add(build)
        staging.mark_failed(self.cfg.state_dir, build)
        self.updating = False
        self.log.error("обновление агента не удалось", op="update", result="failed", error_code=code, build=build)

    async def _restart_process(self) -> None:
        """Перезапуск агента из подготовленной сборки (os.execve); в тестах подменяется exec_fn."""
        self.stopping = True
        self.journal.close()
        execve = self.exec_fn or os.execve
        if not staging.maybe_reexec(self.argv, self.cfg.state_dir, execve=execve):
            self.stopping = False
            raise OSError("не удалось перезапуститься из подготовленной сборки")
        self._stop.set()                              # exec_fn вернулся (тесты): завершить цикл

    # ------------------------------------------------------------------ восстановление после перезапуска

    def _resume_orphan_downloads(self) -> None:
        """Незавершённые загрузки из журнала дозагружаются локально: при повторной выдаче блока файл уже готов."""
        for e in self.journal.pending():
            t = asyncio.create_task(self._resume_entry(e))
            self._tasks.append(t)

    async def _resume_entry(self, e) -> None:
        try:
            plan = DownloadPlan(**e.plan)
            res = await download(plan, self.storage, e.meta, client=self.http, limiters=self.limiters,
                                 cfg=self.check_cfg, min_free_gb=self.min_free_gb, server=self.cfg.name,
                                 journal=self.journal, sleep=self.sleep)
            self.log.info("незавершённая загрузка восстановлена", op="resume", item_id=plan.item_id,
                          result="ok", size=res.size)
        except (Cancelled, DiskLow):
            pass
        except Exception as ex:  # noqa: BLE001
            self.log.warning("не удалось восстановить загрузку", op="resume", item_id=e.item_id,
                             error_code=type(ex).__name__)
            self.journal.remove(e.item_id)
