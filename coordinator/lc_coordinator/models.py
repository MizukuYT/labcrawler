"""Схема БД (разделы 5.3, 17). Время — всегда timestamptz в UTC."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String,
    Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from lc_common.states import ChunkStatus, ItemStatus, JobState


class Base(DeclarativeBase):
    pass


def _in(col: str, enum) -> str:
    return f"{col} IN ({', '.join(repr(e.value) for e in enum)})"


def ts(**kw: Any):
    return mapped_column(DateTime(timezone=True), **kw)


NOW = func.now()


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(32), unique=True)  # viewer|operator|administrator


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = ts(server_default=NOW)


class UserRole(Base):
    __tablename__ = "user_roles"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True)


class Worker(Base):
    __tablename__ = "workers"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    host: Mapped[str] = mapped_column(String(255))
    ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    ssh_user: Mapped[str | None] = mapped_column(String(64))
    ssh_key_ref: Mapped[str | None] = mapped_column(String(255))  # ссылка на секрет, не сам ключ
    auth_method: Mapped[str] = mapped_column(String(16), default="key")
    storage_path: Mapped[str] = mapped_column(String(512))
    min_free_space_gb: Mapped[float] = mapped_column(Float, default=0)
    threads: Mapped[int | None] = mapped_column(Integer)  # индивидуальное значение
    rate_limit_rps: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="registered")
    agent_version: Mapped[str | None] = mapped_column(String(32))
    build_id: Mapped[str | None] = mapped_column(String(32))     # хэш исходного кода агента (автообновление)
    enroll_token_hash: Mapped[str | None] = mapped_column(String(64))
    token_hash: Mapped[str | None] = mapped_column(String(64))
    last_addr: Mapped[str | None] = mapped_column(String(64))
    last_heartbeat_at: Mapped[datetime | None] = ts()
    resources: Mapped[dict | None] = mapped_column(JSONB)  # последний heartbeat
    desired: Mapped[dict | None] = mapped_column(JSONB)
    config_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = ts(server_default=NOW)
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)
    __table_args__ = (
        CheckConstraint("status IN ('registered','online','offline','disabled')", name="ck_workers_status"),
    )


class WorkerMetric(Base):
    __tablename__ = "worker_metrics"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workers.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = ts(server_default=NOW)
    # технические метрики (раздел 12)
    cpu_percent: Mapped[float | None] = mapped_column(Float)
    load1: Mapped[float | None] = mapped_column(Float)
    ram_total: Mapped[int | None] = mapped_column(BigInteger)
    ram_used: Mapped[int | None] = mapped_column(BigInteger)
    swap_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_total: Mapped[int | None] = mapped_column(BigInteger)
    disk_free: Mapped[int | None] = mapped_column(BigInteger)
    disk_read_bps: Mapped[float | None] = mapped_column(Float)
    disk_write_bps: Mapped[float | None] = mapped_column(Float)
    net_in_bps: Mapped[float | None] = mapped_column(Float)
    net_out_bps: Mapped[float | None] = mapped_column(Float)
    open_files: Mapped[int | None] = mapped_column(Integer)
    connections: Mapped[int | None] = mapped_column(Integer)
    agent_uptime_s: Mapped[float | None] = mapped_column(Float)
    # прикладные метрики
    ids_per_s: Mapped[float | None] = mapped_column(Float)
    http_requests: Mapped[int | None] = mapped_column(BigInteger)
    http_status: Mapped[dict | None] = mapped_column(JSONB)  # {"200": n, "404": n, ...}
    found: Mapped[int | None] = mapped_column(BigInteger)
    active_checks: Mapped[int | None] = mapped_column(Integer)
    active_downloads: Mapped[int | None] = mapped_column(Integer)
    download_bps: Mapped[float | None] = mapped_column(Float)
    avg_check_ms: Mapped[float | None] = mapped_column(Float)
    avg_download_s: Mapped[float | None] = mapped_column(Float)
    queue_size: Mapped[int | None] = mapped_column(Integer)
    retries: Mapped[int | None] = mapped_column(BigInteger)
    final_errors: Mapped[int | None] = mapped_column(BigInteger)
    oldest_queue_age_s: Mapped[float | None] = mapped_column(Float)
    extra: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (Index("ix_worker_metrics_worker_ts", "worker_id", "ts"),)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    state: Mapped[str] = mapped_column(String(16), default=JobState.created.value)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    config: Mapped[dict] = mapped_column(JSONB)
    range_start: Mapped[int] = mapped_column(BigInteger)
    range_end: Mapped[int | None] = mapped_column(BigInteger)  # NULL = без верхней границы
    next_start: Mapped[int] = mapped_column(BigInteger)  # курсор выдачи новых блоков
    chunk_size: Mapped[int] = mapped_column(Integer, default=5000)
    lease_seconds: Mapped[int] = mapped_column(Integer, default=30)
    desired_version: Mapped[int] = mapped_column(Integer, default=0)
    stop_reason: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = ts(server_default=NOW)
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)
    started_at: Mapped[datetime | None] = ts()
    finished_at: Mapped[datetime | None] = ts()
    __table_args__ = (
        CheckConstraint(_in("state", JobState), name="ck_jobs_state"),
        CheckConstraint("range_start >= 0", name="ck_jobs_range_start"),
        CheckConstraint("range_end IS NULL OR range_end >= range_start", name="ck_jobs_range_order"),
    )


class JobWorker(Base):
    __tablename__ = "job_workers"
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workers.id", ondelete="CASCADE"), primary_key=True)
    threads: Mapped[int | None] = mapped_column(Integer)  # приоритетнее глобального значения
    rate_limit_rps: Mapped[float | None] = mapped_column(Float)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    standby: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")          # резервный сервер: подключается автомасштабированием
    download_threads: Mapped[int | None] = mapped_column(Integer)          # отдельная очередь загрузок (потоки)
    bandwidth_bps: Mapped[float | None] = mapped_column(Float)             # доля пропускной способности (контроллер)
    added_at: Mapped[datetime] = ts(server_default=NOW)


class RangeChunk(Base):
    __tablename__ = "range_chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    range_start: Mapped[int] = mapped_column(BigInteger)
    range_end: Mapped[int] = mapped_column(BigInteger)
    next_id: Mapped[int] = mapped_column(BigInteger)  # контрольная точка
    status: Mapped[str] = mapped_column(String(16), default=ChunkStatus.queued.value)
    leased_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    leased_at: Mapped[datetime | None] = ts()  # время выдачи
    lease_expires_at: Mapped[datetime | None] = ts()
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    retry_ids: Mapped[list | None] = mapped_column(JSONB)  # точечный повтор: обработать только эти ID
    trace_id: Mapped[str | None] = mapped_column(String(32))  # трейс жизненного цикла блока
    created_at: Mapped[datetime] = ts(server_default=NOW)
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)
    __table_args__ = (
        UniqueConstraint("job_id", "range_start", "range_end", name="uq_chunks_job_range"),
        CheckConstraint(_in("status", ChunkStatus), name="ck_chunks_status"),
        CheckConstraint("range_end >= range_start", name="ck_chunks_order"),
        Index("ix_chunks_lease", "job_id", "status", "lease_expires_at"),
    )


class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    external_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default=ItemStatus.pending.value)
    reason_code: Mapped[str | None] = mapped_column(String(48))
    http_status: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    chunk_id: Mapped[int | None] = mapped_column(ForeignKey("range_chunks.id", ondelete="SET NULL"))
    worker_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = ts(server_default=NOW)
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)
    __table_args__ = (
        UniqueConstraint("job_id", "external_id", name="uq_items_job_external"),
        CheckConstraint(_in("status", ItemStatus), name="ck_items_status"),
        Index("ix_items_job_status", "job_id", "status"),
    )


class MediaMetadata(Base):
    __tablename__ = "media_metadata"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), unique=True)
    title: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    download_url: Mapped[str | None] = mapped_column(Text)
    mime: Mapped[str | None] = mapped_column(String(128))
    size: Mapped[int | None] = mapped_column(BigInteger)
    discovered_at: Mapped[datetime | None] = ts()
    extra: Mapped[dict | None] = mapped_column(JSONB)  # uuid, длительность, качества, hls_url...


class Download(Base):
    __tablename__ = "downloads"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    worker_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    bytes_total: Mapped[int | None] = mapped_column(BigInteger)
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0)
    checksum: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(48))
    started_at: Mapped[datetime | None] = ts()
    finished_at: Mapped[datetime | None] = ts()
    __table_args__ = (UniqueConstraint("item_id", "attempt", name="uq_downloads_item_attempt"),)


class FileRec(Base):
    __tablename__ = "files"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    download_id: Mapped[int] = mapped_column(ForeignKey("downloads.id", ondelete="CASCADE"))
    storage_path: Mapped[str] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(BigInteger)
    mime: Mapped[str | None] = mapped_column(String(128))
    checksum: Mapped[str | None] = mapped_column(String(64))
    server_name: Mapped[str | None] = mapped_column(String(64))
    downloaded_at: Mapped[datetime | None] = ts()
    dedup_of: Mapped[int | None] = mapped_column(ForeignKey("files.id", ondelete="SET NULL", name="fk_files_dedup_of"))   # дубликат по SHA-256
    replica_uri: Mapped[str | None] = mapped_column(Text)            # копия в объектном хранилище
    replica_etag: Mapped[str | None] = mapped_column(String(80))
    replicated_at: Mapped[datetime | None] = ts()
    replica_error: Mapped[str | None] = mapped_column(String(128))
    deleted_at: Mapped[datetime | None] = ts()                       # удалён пользователем из библиотеки (файлов на сервере уже нет)
    __table_args__ = (
        UniqueConstraint("download_id", "storage_path", name="uq_files_download_path"),
        Index("ix_files_checksum", "checksum", "size"),
    )


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = ts(server_default=NOW)
    level: Mapped[str] = mapped_column(String(8), default="INFO")  # DEBUG|INFO|WARNING|ERROR|ALERT
    component: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[int | None] = mapped_column(Integer)
    worker_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    chunk_id: Mapped[int | None] = mapped_column(Integer)
    item_id: Mapped[int | None] = mapped_column(BigInteger)
    op: Mapped[str | None] = mapped_column(String(48))
    result: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(48))
    message: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (
        Index("ix_events_job_ts", "job_id", "ts"),
        Index("ix_events_worker_ts", "worker_id", "ts"),
    )


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = ts(server_default=NOW)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor: Mapped[str] = mapped_column(String(64), default="system")  # имя пользователя/агента
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (Index("ix_audit_ts", "ts"),)


# ---------------------------------------------------------------- раздел 24: расширения


class TraceSpan(Base):
    """Спан распределённой трассировки (координатор и агенты пишут в одну таблицу)."""
    __tablename__ = "trace_spans"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trace_id: Mapped[str] = mapped_column(String(32))
    span_id: Mapped[str] = mapped_column(String(16))
    parent_id: Mapped[str | None] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(96))
    service: Mapped[str] = mapped_column(String(64))
    worker_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    job_id: Mapped[int | None] = mapped_column(Integer)
    chunk_id: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = ts()
    duration_ms: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    attrs: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (
        UniqueConstraint("trace_id", "span_id", name="uq_spans_trace_span"),
        Index("ix_spans_trace", "trace_id"),
        Index("ix_spans_started", "started_at"),
        Index("ix_spans_chunk", "chunk_id"),
    )


class CoordinatorNode(Base):
    """Экземпляр координатора (режим высокой доступности)."""
    __tablename__ = "coordinator_nodes"
    node_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    url: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime] = ts(server_default=NOW)
    last_seen: Mapped[datetime] = ts(server_default=NOW)
    is_leader: Mapped[bool] = mapped_column(Boolean, default=False)
    leader_since: Mapped[datetime | None] = ts()


class AppSetting(Base):
    """Небольшие общие настройки и состояние фоновых контроллеров (одинаковы для всех экземпляров координатора)."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, default=dict)
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)


class UserQuota(Base):
    __tablename__ = "user_quotas"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    max_active_jobs: Mapped[int | None] = mapped_column(Integer)       # не завершённые задания
    max_running_jobs: Mapped[int | None] = mapped_column(Integer)      # одновременно выполняющиеся
    max_ids_per_job: Mapped[int | None] = mapped_column(BigInteger)    # размер диапазона одного задания
    max_servers_per_job: Mapped[int | None] = mapped_column(Integer)
    max_total_bytes: Mapped[int | None] = mapped_column(BigInteger)    # скачано всеми заданиями пользователя
    updated_at: Mapped[datetime] = ts(server_default=NOW, onupdate=NOW)


class NotificationChannel(Base):
    __tablename__ = "notification_channels"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))        # email | telegram | webhook
    config: Mapped[dict] = mapped_column(JSONB)           # только ссылки на секреты, не сами секреты
    min_level: Mapped[str] = mapped_column(String(8), default="WARNING")
    ops: Mapped[list | None] = mapped_column(JSONB)       # префиксы операций; пусто = по умолчанию
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = ts(server_default=NOW)
    __table_args__ = (CheckConstraint("kind IN ('email','telegram','webhook')", name="ck_channels_kind"),)


class Notification(Base):
    """Исходящее уведомление (outbox): доставляется фоновой задачей с повторами."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("notification_channels.id", ondelete="CASCADE"))
    event_id: Mapped[int | None] = mapped_column(BigInteger)
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    level: Mapped[str] = mapped_column(String(8), default="INFO")
    status: Mapped[str] = mapped_column(String(12), default="pending")     # pending | sent | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = ts(server_default=NOW)
    next_try_at: Mapped[datetime] = ts(server_default=NOW)
    sent_at: Mapped[datetime | None] = ts()
    __table_args__ = (
        UniqueConstraint("channel_id", "event_id", name="uq_notifications_channel_event"),
        Index("ix_notifications_status", "status", "next_try_at"),
    )
