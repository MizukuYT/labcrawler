"""Дедупликация файлов по контрольной сумме на стороне агента (раздел 24).

После загрузки у файла известны SHA-256 и размер. Если на этом же сервере уже лежит файл с такой же парой, новая копия
заменяется жёсткой ссылкой на него (`os.link` + атомарное переименование): данные хранятся один раз, а каждый материал
сохраняет свой каталог и `metadata.json`. Перед связыванием оригинал перечитывается и сверяется по SHA-256 — ссылка на
повреждённый файл не создаётся. Режим `reference` дополнительно заменяет копию, чей оригинал лежит на ДРУГОМ сервере,
указателем `reference.json` (координатор сообщает такие дубликаты в ответе на progress).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from lc_agent.downloader import _sha_of, write_json_atomic
from lc_agent.journal import Journal
from lc_common.paths import is_inside_pure


def _update_metadata(item_dir: Path, patch: dict) -> None:
    meta = item_dir / "metadata.json"
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.update(patch)
    write_json_atomic(meta, data)


async def apply_local(journal: Journal | None, storage: Path, path: Path, sha256: str, size: int,
                      mode: str = "link") -> dict | None:
    """Связать файл с ранее сохранённым идентичным. Возвращает {"of", "method", "saved"} либо None (не дубликат).

    Новый файл регистрируется в индексе, если дубликата нет."""
    if mode == "off" or journal is None or not sha256:
        return None
    existing = journal.blob_get(sha256, size)
    if existing:
        ep = Path(existing)
        if ep.resolve() == path.resolve():
            return None
        ok = ep.is_file() and ep.stat().st_size == size and is_inside_pure(str(storage), str(ep))
        if ok and os.path.samefile(ep, path):
            return {"of": str(ep), "method": "hardlink", "saved": size}
        if ok:
            # оригинал перечитываем: ссылка на повреждённый файл недопустима
            actual = await asyncio.to_thread(lambda: _sha_of(ep).hexdigest())
            if actual == sha256:
                tmp = path.with_name(path.name + ".dedup.tmp")
                try:
                    os.link(ep, tmp)
                    os.replace(tmp, path)
                except OSError:                        # другая файловая система и т.п.: оставляем независимую копию
                    tmp.unlink(missing_ok=True)
                    return None
                info = {"of": str(ep), "method": "hardlink", "saved": size}
                _update_metadata(path.parent, {"dedup": info})
                return info
        journal.blob_remove(sha256, size)              # индекс устарел: файла нет/изменён
    journal.blob_put(sha256, size, str(path))
    return None


def apply_reference(storage: Path, item_dir: Path, of: dict) -> int:
    """Заменить локальные данные материала указателем на оригинал на другом сервере. Возвращает освобождённые байты."""
    freed = 0
    for p in list(item_dir.iterdir()):
        if p.is_file() and p.name != "metadata.json" and not p.name.endswith((".part", ".tmp")):
            freed += p.stat().st_size
            p.unlink()
    write_json_atomic(item_dir / "reference.json", {"duplicate_of": of})
    _update_metadata(item_dir, {"dedup": {"of": of, "method": "reference"}})
    return freed
