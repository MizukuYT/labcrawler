"""Репликация файлов в объектное хранилище (раздел 24).

После успешной загрузки материала (и подтверждения координатором) агент копирует файлы каталога материала в хранилище:
* `s3` — любое S3-совместимое (AWS S3, MinIO, Ceph…) через boto3: многочастная загрузка для больших файлов, SHA-256 в
  метаданных объекта, проверка размера после загрузки (HEAD);
* `dir` — смонтированный каталог/сетевая шара (атомарная запись и проверка SHA-256).
Ключи доступа берутся только из файлов/окружения агента по ссылкам (`file:/run/secrets/x`, `env:NAME`) и никуда не
отправляются. Результат (URI, ETag, ошибки) сообщается координатору отдельным запросом `/replicas`.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from pathlib import Path
from typing import Protocol

from lc_agent.downloader import _sha_of
from lc_common.paths import item_dir

DATA_SUFFIX_SKIP = (".part", ".tmp")


class ReplicationError(Exception):
    pass


def read_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    if ref.startswith("env:"):
        v = os.environ.get(ref[4:])
        if v is None:
            raise ReplicationError(f"переменная окружения {ref[4:]} не задана")
        return v
    p = Path(ref[5:] if ref.startswith("file:") else ref)
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise ReplicationError(f"секрет недоступен ({type(e).__name__})") from None


def item_files(d: Path) -> list[Path]:
    """Файлы материала для репликации: данные и metadata.json; временные и служебные дорожки пропускаются."""
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.is_file() and not p.name.endswith(DATA_SUFFIX_SKIP) and ".track-" not in p.name:
            out.append(p)
    return out


class Store(Protocol):
    def put_file(self, path: Path, key: str, sha256: str) -> dict: ...


class S3Store:
    def __init__(self, cfg: dict):
        try:
            import boto3
            from boto3.s3.transfer import TransferConfig
            from botocore.config import Config
        except ImportError:
            raise ReplicationError("для репликации в S3 нужен пакет boto3") from None
        self.bucket = cfg["bucket"]
        self.prefix = (cfg.get("prefix") or "").strip("/")
        verify = cfg.get("verify_tls", True)
        self.client = boto3.client(
            "s3", endpoint_url=cfg.get("endpoint_url"), region_name=cfg.get("region") or "us-east-1",
            aws_access_key_id=read_ref(cfg.get("access_key_ref")), aws_secret_access_key=read_ref(cfg.get("secret_key_ref")),
            verify=verify, config=Config(retries={"max_attempts": 4, "mode": "standard"}, s3={"addressing_style": "path"},
                                         # совместимость с S3-подобными хранилищами (MinIO, Ceph…): CRC-суммы только по требованию
                                         request_checksum_calculation="when_required",
                                         response_checksum_validation="when_required"))
        self.transfer = TransferConfig(multipart_threshold=64 * 1024 ** 2, multipart_chunksize=16 * 1024 ** 2,
                                       max_concurrency=int(cfg.get("max_concurrency") or 2))

    def key_for(self, rel: str) -> str:
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def put_file(self, path: Path, key: str, sha256: str) -> dict:
        size = path.stat().st_size
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"Metadata": {"sha256": sha256}},
                                Config=self.transfer)
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        if head["ContentLength"] != size:
            raise ReplicationError(f"размер в хранилище {head['ContentLength']} != {size}")
        if head.get("Metadata", {}).get("sha256") not in (None, sha256):
            raise ReplicationError("контрольная сумма объекта не совпала")
        return {"uri": f"s3://{self.bucket}/{key}", "etag": str(head.get("ETag", "")).strip('"'), "size": size}


class DirStore:
    def __init__(self, cfg: dict):
        self.root = Path(cfg["path"])
        self.prefix = (cfg.get("prefix") or "").strip("/")
        self.root.mkdir(parents=True, exist_ok=True)

    def key_for(self, rel: str) -> str:
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def put_file(self, path: Path, key: str, sha256: str) -> dict:
        dest = (self.root / key).resolve()
        if self.root.resolve() not in dest.parents:
            raise ReplicationError("путь вне каталога хранилища")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        shutil.copyfile(path, tmp)
        if _sha_of(tmp).hexdigest() != sha256:
            tmp.unlink(missing_ok=True)
            raise ReplicationError("контрольная сумма копии не совпала")
        os.replace(tmp, dest)
        return {"uri": dest.as_uri(), "etag": sha256[:32], "size": dest.stat().st_size}


def build_store(cfg: dict) -> Store:
    kind = cfg.get("kind") or "s3"
    if kind == "s3":
        if not (cfg.get("bucket") and cfg.get("endpoint_url")):
            raise ReplicationError("не заданы bucket/endpoint_url")
        return S3Store(cfg)
    if kind == "dir":
        if not cfg.get("path"):
            raise ReplicationError("не задан path")
        return DirStore(cfg)
    raise ReplicationError(f"неизвестный тип хранилища {kind!r}")


def replicate_item_sync(store, storage: Path, item_id: int) -> list[dict]:
    """Блокирующая часть (выполняется в потоке): [{path, uri, size, sha256, etag} | {path, error}]."""
    d = item_dir(storage, item_id)
    root = storage.resolve()
    out: list[dict] = []
    for p in item_files(d):
        rel = p.resolve().relative_to(root).as_posix()
        try:
            sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.stat().st_size < 4 * 1024 ** 2 else _sha_of(p).hexdigest()
            info = store.put_file(p, store.key_for(rel), sha)
            out.append({"path": str(p), "sha256": sha, **info})
        except Exception as e:  # noqa: BLE001 — любой сбой хранилища фиксируется как ошибка файла
            out.append({"path": str(p), "error": f"{type(e).__name__}: {str(e)[:100]}"})
    return out


async def replicate_item(store, storage: Path, item_id: int) -> list[dict]:
    return await asyncio.to_thread(replicate_item_sync, store, storage, item_id)
