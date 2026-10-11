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
