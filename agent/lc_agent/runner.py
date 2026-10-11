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
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

from lc_agent import sysmetrics
from lc_agent.checker import CheckCfg, CheckOutcome, DownloadPlan, check_id
from lc_agent.client import AuthError, CoordinatorClient, CoordinatorError, StaleLeaseError, Unavailable
from lc_agent.config import AgentConfig
from lc_agent import downloader as _dl
from lc_agent.downloader import Cancelled, DiskLow, DownloadError, download, remove_item_dir, write_metadata
from lc_agent.journal import Journal
from lc_agent.ratelimit import DynamicLimiter, Limiters
from lc_common.logging import get_logger
from lc_common.progress import EwmaRate
from lc_common.schemas import (
    ActiveDownload, CompleteReq, FailReq, HeartbeatReq, HeartbeatResp, ItemResult, LeasedChunk, ProgressReq, RegisterReq,
)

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
    dl_tasks: set = field(default_factory=set)
    fin_task: asyncio.Task | None = None
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # отправки результатов блока строго по очереди

    @property
    def downloads_running(self) -> bool:
        return any(not t.done() for t in self.dl_tasks)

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
        self.dl_slots = DynamicLimiter(2)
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

    # ------------------------------------------------------------------ старт/остановка

    async def start(self) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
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
                       asyncio.create_task(self._flush_loop(), name="flush")]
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
                                   "worker_id": resp.worker_id, "token": resp.token}), encoding="utf-8")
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
            current_chunk_id=cur, config_version=self.config_version)
        resp = await self.client.heartbeat(req)
        self.hb_ok = True
        self.heartbeat_interval = float(resp.heartbeat_interval)
        if resp.desired and resp.config_version != self.config_version:
            await self._apply_desired(resp.desired)
            self.config_version = resp.config_version
        elif resp.desired:
            self.desired["job_state"] = resp.desired.get("job_state")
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
        await self.dl_slots.set_limit(max(1, min(t, max(2, t // 2))))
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
        self.log.info("конфигурация применена", op="config", result="ok", threads=t)

    # ------------------------------------------------------------------ аренда блоков

    async def _lease_loop(self) -> None:
        while not self.stopping:
            if self.cancelling or self.disabled or len([c for c in self.ctxs if not c.lost]) >= MAX_CHUNKS:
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
                self.log.error("ошибка обработки блока", op="chunk", chunk_id=ctx.chunk.chunk_id,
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
                outcomes = await asyncio.gather(*(self._check_one(i) for i in batch))
                for oc in outcomes:
                    self._absorb(ctx, oc)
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

    def _absorb(self, ctx: ChunkCtx, oc: CheckOutcome) -> None:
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
            t = asyncio.create_task(self._download_task(ctx, oc))
            ctx.dl_tasks.add(t)
            t.add_done_callback(ctx.dl_tasks.discard)

    async def _download_task(self, ctx: ChunkCtx, oc: CheckOutcome) -> None:
        plan: DownloadPlan = oc.plan  # type: ignore[assignment]
        r = oc.result
        i = r.external_id
        meta = {"source_url": r.source_url, "discovered_at": r.discovered_at.isoformat() if r.discovered_at else None,
                "extra": r.extra}
        try:
            async with self.dl_slots:
                if ctx.cancel.is_set():
                    return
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
            ctx.outbox.append(r.model_copy(update={
                "status": "completed", "reason_code": None, "size": res.size, "mime": res.mime, "checksum": res.sha256,
                "local_path": str(res.path), "downloaded_at": datetime.now(timezone.utc), "download_attempt": 1,
                "bytes_done": res.size}))
            ctx.pending_dl.discard(i)
        except Cancelled:
            return                                   # блок будет возвращён с контрольной точкой до этого ID
        except DiskLow:
            ctx.outbox.append(r.model_copy(update={"status": "retry_wait", "reason_code": "disk_low"}))
            ctx.pending_dl.discard(i)
        except DownloadError as e:
            self.stats.final_errors += 1
            ctx.outbox.append(r.model_copy(update={"status": "failed", "reason_code": f"download_{e.code}"}))
            ctx.pending_dl.discard(i)
        except Exception as e:  # noqa: BLE001
            self.stats.final_errors += 1
            ctx.outbox.append(r.model_copy(update={"status": "failed", "reason_code": "download_error"}))
            self.log.error("сбой загрузки", op="download", item_id=i, error_code=type(e).__name__)
            ctx.pending_dl.discard(i)
        finally:
            self.active_dl.pop(i, None)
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
                req = ProgressReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt, next_id=ctx.checkpoint,
                                  items=batch)
                try:
                    resp = await self.client.progress(req)
                except StaleLeaseError:
                    self._mark_lost(ctx)
                    return
                except (Unavailable, CoordinatorError) as e:
                    self.log.warning("progress не доставлен", op="progress", chunk_id=ctx.chunk.chunk_id,
                                     result="retry", error_code=type(e).__name__)
                    return
                del ctx.outbox[:len(batch)]     # новые элементы дописываются только в конец
                self._drop_duplicates(resp.get("duplicates") or [])
                ctx.last_contact = time.monotonic()
                sent_any = True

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
                await self.client.complete(CompleteReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt))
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
            await self.client.fail(FailReq(chunk_id=ctx.chunk.chunk_id, attempt=ctx.chunk.attempt,
                                           error_code="cancelled", next_id=ctx.checkpoint))
            self.log.info("блок возвращён с контрольной точкой", op="release", chunk_id=ctx.chunk.chunk_id, result="ok")
        except StaleLeaseError:
            self._mark_lost(ctx)
        except CoordinatorError as e:
            self.log.warning("release не доставлен (аренда истечёт сама)", op="release", error_code=type(e).__name__)

    # ------------------------------------------------------------------ восстановление после перезапуска

    def _resume_orphan_downloads(self) -> None:
        """Незавершённые загрузки из журнала дозагружаются локально: при повторной выдаче блока файл уже готов."""
        for e in self.journal.pending():
            t = asyncio.create_task(self._resume_entry(e))
            self._tasks.append(t)

    async def _resume_entry(self, e) -> None:
        try:
            plan = DownloadPlan(**e.plan)
            async with self.dl_slots:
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
