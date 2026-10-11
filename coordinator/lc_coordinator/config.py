"""Конфигурация задания и серверов (раздел 4) с валидацией."""
from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lc_common.ranges import IdRange, RangeError, parse_range


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ServerCfg(_Strict):
    name: str = Field(min_length=1, max_length=64)
    host: str = Field(min_length=1, max_length=255)
    ssh_port: int = Field(22, ge=1, le=65535)
    ssh_user: str | None = Field(None, max_length=64)
    auth_method: Literal["key", "password_ref"] = "key"
    # ссылка на секрет (путь к файлу / file:… / env:…); сам ключ в конфигурации запрещён
    ssh_key: str | None = Field(None, max_length=512)
    ssh_password_ref: str | None = Field(None, max_length=512)
    threads: int | None = Field(None, ge=1, le=4096)
    storage_path: str = Field(min_length=1, max_length=512)
    min_free_space_gb: float = Field(0, ge=0)
    rate_limit_rps: float | None = Field(None, gt=0)
    download_threads: int | None = Field(None, ge=1, le=4096)   # отдельная очередь загрузок; по умолчанию — от числа потоков
    standby: bool = False                                        # резервный сервер: включается автомасштабированием

    @field_validator("ssh_key", "ssh_password_ref")
    @classmethod
    def _no_inline_secret(cls, v: str | None) -> str | None:
        if v is not None and ("BEGIN" in v or "\n" in v or "\r" in v):
            raise ValueError("секреты задаются только ссылкой (путь/менеджер секретов), не значением")
        return v

    @model_validator(mode="after")
    def _auth(self):
        if self.auth_method == "key" and not self.ssh_key and self.ssh_user:
            # ключ может быть сконфигурирован позже в менеджере секретов; не требуем
            pass
        if self.auth_method == "password_ref" and not self.ssh_password_ref:
            raise ValueError("для auth_method=password_ref нужна ссылка ssh_password_ref")
        return self


class AdaptiveChunksCfg(_Strict):
    """Размер блока подстраивается под скорость сервера: быстрый получает крупнее, медленный — мельче (раздел 24)."""
    enabled: bool = False
    target_seconds: float = Field(20.0, gt=0, le=3600)     # на сколько секунд работы рассчитан блок
    min_size: int = Field(10, ge=1)
    max_size: int | None = Field(None, ge=1)               # по умолчанию 4 x chunk_size

    @model_validator(mode="after")
    def _order(self):
        if self.max_size is not None and self.max_size < self.min_size:
            raise ValueError("adaptive_chunks.max_size < min_size")
        return self


class ProvisionCfg(_Strict):
    """Шаблон сервера, который координатор регистрирует сам и передаёт внешнему оркестратору (hook_url)."""
    name_prefix: str = Field("auto", min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    host: str = "auto"
    storage_path: str = "/data/videos"
    threads: int = Field(8, ge=1, le=4096)
    min_free_space_gb: float = Field(0, ge=0)


class AutoscaleCfg(_Strict):
    """Автоматическое масштабирование агентов (раздел 24)."""
    enabled: bool = False
    min_servers: int = Field(1, ge=0)
    max_servers: int | None = Field(None, ge=1)
    scale_up_eta_s: float = Field(300.0, gt=0)             # оставшееся время больше — подключить ещё сервер
    scale_down_eta_s: float = Field(30.0, ge=0)            # меньше — освободить лишний
    cooldown_s: float = Field(30.0, ge=0)
    step: int = Field(1, ge=1, le=16)
    hook_url: str | None = None                             # внешний оркестратор (хосты — из LC_HOOK_ALLOWED_HOSTS)
    provision: ProvisionCfg | None = None

    @field_validator("hook_url")
    @classmethod
    def _hook(cls, v: str | None) -> str | None:
        if v is not None and urlparse(v).scheme not in ("http", "https"):
            raise ValueError("hook_url должен начинаться с http:// или https://")
        return v

    @model_validator(mode="after")
    def _order(self):
        if self.max_servers is not None and self.max_servers < self.min_servers:
            raise ValueError("autoscale.max_servers < min_servers")
        if self.provision is not None and not self.hook_url:
            raise ValueError("autoscale.provision требует hook_url")
        return self


class BandwidthCfg(_Strict):
    """Управление пропускной способностью загрузок (раздел 24)."""
    limit_mbps: float | None = Field(None, gt=0)           # общий потолок на все серверы, Мбит/с
    auto: bool = False                                      # автоподстройка потолка по ответам сервиса (AIMD)
    min_mbps: float = Field(1.0, gt=0)


class DedupCfg(_Strict):
    """Дедупликация по контрольной сумме (раздел 24): off | link (жёсткие ссылки на сервере) | reference (+между серверами)."""
    mode: Literal["off", "link", "reference"] = "link"


class ReplicationCfg(_Strict):
    """Репликация файлов в объектное хранилище (раздел 24). Ключи — только ссылки на файлы/окружение агента."""
    enabled: bool = False
    kind: Literal["s3", "dir"] = "s3"
    endpoint_url: str | None = None
    bucket: str | None = Field(None, max_length=63)
    prefix: str = Field("", max_length=200)
    region: str = "us-east-1"
    access_key_ref: str | None = Field(None, max_length=512)
    secret_key_ref: str | None = Field(None, max_length=512)
    path: str | None = Field(None, max_length=512)         # для kind=dir (смонтированное хранилище)
    delete_local: bool = False
    verify_tls: bool | str = True
    max_concurrency: int = Field(2, ge=1, le=32)

    @field_validator("access_key_ref", "secret_key_ref")
    @classmethod
    def _no_inline(cls, v: str | None) -> str | None:
        if v is not None and ("\n" in v or "BEGIN" in v):
            raise ValueError("ключи задаются только ссылкой (путь к файлу или env:ИМЯ)")
        return v

    @model_validator(mode="after")
    def _need(self):
        if self.enabled and self.kind == "s3" and not (self.endpoint_url and self.bucket):
            raise ValueError("replication: для s3 нужны endpoint_url и bucket")
        if self.enabled and self.kind == "dir" and not self.path:
            raise ValueError("replication: для dir нужен path")
        return self


class LimitsCfg(_Strict):
    """Квоты самого задания (раздел 24): по достижении задание останавливается с причиной quota_*."""
    max_total_bytes: int | None = Field(None, ge=1)
    max_files: int | None = Field(None, ge=1)


class JobCfg(_Strict):
    range: IdRange = IdRange(0, None)
    url_template: str = "http://kinescope.io/{id}"
    allowed_hosts: list[str] | None = None
    # explicit_only — только явное разрешение сервиса (прямая ссылка + флаг); open_streams — ещё и потоки HLS, которые
    # сервис открыто отдаёт анонимному клиенту (VOD без шифрования/DRM). По умолчанию для kinescope.io — open_streams.
    download_policy: Literal["explicit_only", "open_streams"] | None = None
    hls_max_height: int | None = Field(None, ge=1)    # потолок качества видео (по высоте); по умолчанию — лучшее
    request_timeout_seconds: float = Field(20, gt=0, le=600)
    max_retries: int = Field(4, ge=0, le=100)
    retry_base_delay_seconds: float = Field(1.0, gt=0)
    retry_max_delay_seconds: float = Field(60.0, gt=0)
    global_rate_limit_rps: float = Field(2.0, gt=0)
    download_rate_limit_rps: float | None = Field(None, gt=0)
    max_connections: int | None = Field(None, ge=1)
    threads: int | None = Field(None, ge=1, le=4096)  # глобальное число потоков
    chunk_size: int = Field(5000, ge=1, le=1_000_000)
    lease_seconds: int = Field(30, ge=1, le=3600)
    stop_on_consecutive_missing: int | None = Field(None, ge=1)  # выкл. по умолчанию
    stop_after_seconds: int | None = Field(None, ge=1)
    stop_after_ids: int | None = Field(None, ge=1)
    max_id: int | None = Field(None, ge=0)
    adaptive_chunks: AdaptiveChunksCfg = Field(default_factory=AdaptiveChunksCfg)
    autoscale: AutoscaleCfg = Field(default_factory=AutoscaleCfg)
    bandwidth: BandwidthCfg = Field(default_factory=BandwidthCfg)
    dedup: DedupCfg = Field(default_factory=DedupCfg)
    replication: ReplicationCfg = Field(default_factory=ReplicationCfg)
    limits: LimitsCfg = Field(default_factory=LimitsCfg)

    @field_validator("range", mode="before")
    @classmethod
    def _range(cls, v: Any) -> IdRange:
        try:
            if v is None or isinstance(v, (str, int)):
                return parse_range(None if v is None else str(v))
            if isinstance(v, IdRange):
                return v
            if isinstance(v, dict):
                unknown = set(v) - {"from", "to"}
                if unknown:
                    raise ValueError(f"неизвестные ключи диапазона: {sorted(unknown)}")
                from lc_common.ranges import range_from_cli

                return range_from_cli(v.get("from"), v.get("to"))
        except RangeError as e:
            raise ValueError(str(e)) from None
        raise ValueError("диапазон должен быть строкой, числом или {from, to}")

    @field_validator("url_template")
    @classmethod
    def _tpl(cls, v: str) -> str:
        if "{id}" not in v:
            raise ValueError("url_template должен содержать {id}")
        if urlparse(v.replace("{id}", "0")).scheme not in ("http", "https"):
            raise ValueError("url_template должен начинаться с http:// или https://")
        return v

    @model_validator(mode="after")
    def _derive(self):
        host = urlparse(self.url_template.replace("{id}", "0")).hostname or ""
        is_kinescope = host == "kinescope.io" or host.endswith(".kinescope.io")
        if self.allowed_hosts is None:
            # сегменты потока лежат на домене CDN сервиса; любые другие хосты (редиректы, ссылки) блокируются
            self.allowed_hosts = [host, "kinescopecdn.net"] if is_kinescope else ([host] if host else [])
        if self.download_policy is None:
            self.download_policy = "open_streams" if is_kinescope else "explicit_only"
        if self.retry_max_delay_seconds < self.retry_base_delay_seconds:
            raise ValueError("retry_max_delay_seconds < retry_base_delay_seconds")
        return self


def effective_threads(server: ServerCfg, job: JobCfg) -> int:
    """Индивидуальное значение имеет приоритет над глобальным (раздел 4)."""
    if server.threads is not None:
        return server.threads
    if job.threads is not None:
        return job.threads
    raise ValueError(f"для сервера {server.name!r} не задано число потоков (ни индивидуально, ни глобально)")


class JobConfig(_Strict):
    job: JobCfg = Field(default_factory=JobCfg)
    servers: list[ServerCfg] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        names = [s.name for s in self.servers]
        if len(set(names)) != len(names):
            raise ValueError("имена серверов должны быть уникальны")
        for s in self.servers:
            effective_threads(s, self.job)  # бросит ValueError, если потоки нигде не заданы
        return self

    def to_storable(self) -> dict:
        """JSON для хранения в jobs.config (диапазон как {from, to}, чтобы config грузился обратно)."""
        d = self.model_dump(mode="json")
        r = self.job.range
        d["job"]["range"] = {"from": r.start, "to": r.end}
        return d

    @classmethod
    def load_yaml(cls, text: str) -> "JobConfig":
        data = yaml.safe_load(text) or {}
        return cls.model_validate(data)
