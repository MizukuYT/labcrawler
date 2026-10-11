"""Скачивание и подготовка пакета обновления агента (раздел 24).

Проверяется всё, что можно проверить до запуска чужого кода: подпись описания пакета ключом сервера (его знают только
агент и координатор), размер, SHA-256 архива, безопасная распаковка (только .py внутри lc_agent/lc_common, без ссылок и
выхода за каталог) и совпадение `build_id` распакованного кода с обещанным.
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from lc_agent import staging
from lc_common import bundle, signing


class UpdateError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def verify_offer(offer: dict, key: bytes | None) -> None:
    for f in ("build", "sha256", "size", "url", "signature"):
        if f not in offer:
            raise UpdateError("bad_offer", f"в предложении нет поля {f}")
    if key is None or not signing.verify_blob(key, offer["signature"], offer["build"], offer["sha256"], offer["size"]):
        raise UpdateError("bad_signature", "подпись предложения обновления неверна")
    if not (0 < int(offer["size"]) <= bundle.MAX_BUNDLE_BYTES):
        raise UpdateError("bad_size", "недопустимый размер пакета")
    if not str(offer["url"]).startswith("/api/agent/"):
        raise UpdateError("bad_url", "недопустимый адрес пакета")


def stage_package(data: bytes, offer: dict, state_dir: Path, current_build: str | None) -> Path:
    """Проверить и разложить архив; назначить его к запуску. Возвращает каталог сборки."""
    if len(data) != int(offer["size"]) or hashlib.sha256(data).hexdigest() != offer["sha256"]:
        raise UpdateError("checksum", "размер или SHA-256 пакета не совпали")
    dest = staging.stage_dir(state_dir, offer["build"])
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        build = bundle.extract_bundle(data, tmp)
    except bundle.BundleError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError("bad_archive", str(e)) from None
    if build != offer["build"]:
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError("build_mismatch", "содержимое пакета не соответствует заявленной сборке")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    staging.activate(state_dir, offer["build"], current_build)
    return dest


async def fetch_and_stage(client, offer: dict, key: bytes | None, state_dir: Path, current_build: str | None) -> Path:
    verify_offer(offer, key)
    data = await client.download_package(offer["url"])
    return stage_package(data, offer, state_dir, current_build)
