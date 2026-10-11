"""DTO протокола координатор <-> агент (общие для обеих сторон). Версия API: 1."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

API_VERSION = "1"


class RegisterReq(BaseModel):
    name: str
    enrollment_token: str
    agent_version: str
    host: str | None = None
    resources: dict[str, Any] = Field(default_factory=dict)


class RegisterResp(BaseModel):
    worker_id: str
    token: str
    signing_key: str | None = None          # ключ подписи служебных сообщений (hex); выдаётся один раз вместе с токеном
    heartbeat_interval: int = 5
    lease_seconds: int = 30


class ActiveDownload(BaseModel):
    item_id: int
    title: str | None = None
    bytes_done: int = 0
    bytes_total: int | None = None
    speed_bps: float = 0.0


class HeartbeatReq(BaseModel):
    agent_version: str
    resources: dict[str, Any] = Field(default_factory=dict)  # CPU, RAM, диск, сеть, IO...
    metrics: dict[str, Any] = Field(default_factory=dict)    # прикладные метрики
    active_checks: int = 0
    active_downloads: list[ActiveDownload] = Field(default_factory=list)
    current_chunk_id: int | None = None
    config_version: int = 0
    addr: str | None = None
    build_id: str | None = None             # хэш исходного кода агента (автообновление)
    update_state: str | None = None         # idle | downloading | staged | failed:<причина>


class HeartbeatResp(BaseModel):
    config_version: int
    desired: dict[str, Any] = Field(default_factory=dict)
    commands: list[str] = Field(default_factory=list)  # например "cancel"
    heartbeat_interval: int = 5


class LeasedChunk(BaseModel):
    chunk_id: int
    job_id: int
    range_start: int
    range_end: int
    next_id: int
    attempt: int
    leased_at: datetime
    lease_expires_at: datetime
    retry_ids: list[int] | None = None
    done_ids: list[int] | None = None       # ID блока, уже окончательно подтверждённые (при повторной выдаче): не обрабатывать
    trace_id: str | None = None             # трейс аренды (распределённая трассировка); корневой спан = trace_id[:16]
    desired: dict[str, Any] = Field(default_factory=dict)


class ItemResult(BaseModel):
    external_id: int
    status: str
    reason_code: str | None = None
    http_status: int | None = None
    attempts: int = 0
    title: str | None = None
    source_url: str | None = None
    download_url: str | None = None
    mime: str | None = None
    size: int | None = None
    checksum: str | None = None
    local_path: str | None = None
    discovered_at: datetime | None = None
    downloaded_at: datetime | None = None
    extra: dict[str, Any] | None = None  # uuid, длительность, качества…
    download_attempt: int | None = None
    bytes_done: int | None = None


class SpanIn(BaseModel):
    trace_id: str
    span_id: str
    parent_id: str | None = None
    name: str
    service: str = "agent"
    start: str | None = None
    duration_ms: float | None = None
    status: str = "ok"
    attrs: dict[str, Any] | None = None


class ProgressReq(BaseModel):
    chunk_id: int
    attempt: int
    next_id: int
    items: list[ItemResult] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    spans: list[SpanIn] = Field(default_factory=list)


class CompleteReq(BaseModel):
    chunk_id: int
    attempt: int
    spans: list[SpanIn] = Field(default_factory=list)


class FailReq(BaseModel):
    chunk_id: int
    attempt: int
    error_code: str = "agent_error"
    next_id: int | None = None
    message: str = ""
    spans: list[SpanIn] = Field(default_factory=list)


class ReplicaFile(BaseModel):
    path: str                                # локальный путь файла на сервере
    uri: str | None = None                   # s3://bucket/key либо путь в хранилище
    size: int | None = None
    sha256: str | None = None
    etag: str | None = None
    error: str | None = None


class ReplicaItem(BaseModel):
    job_id: int
    external_id: int
    files: list[ReplicaFile] = Field(default_factory=list)


class ReplicasReq(BaseModel):
    items: list[ReplicaItem] = Field(default_factory=list)


class HeldItem(BaseModel):
    job_id: int
    external_id: int


class ReconcileReq(BaseModel):
    """Завершённые материалы, лежащие на диске агента (сверка с координатором после сбоев)."""
    items: list[HeldItem] = Field(default_factory=list, max_length=2000)
