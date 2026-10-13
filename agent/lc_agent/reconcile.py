"""Сверка файлов на диске агента с реестром координатора (устранение «осиротевших» копий).

Если агент погиб между загрузкой файла и отправкой результата, блок уходит другому серверу, тот скачивает материал заново и
сообщает о нём; у вернувшегося агента остаётся копия, о которой координатор не знает. Поэтому после старта и затем
периодически агент перечисляет завершённые материалы на диске (по `metadata.json`: статус `completed`, `job_id`, `id`) и
спрашивает координатора, какие из них уже подтверждены у ДРУГОГО сервера. Эти копии удаляются. Сверка не трогает материалы,
которыми владеет сам агент, и материалы без `job_id` (скачанные старыми версиями).
"""
from __future__ import annotations

import json
from pathlib import Path

BATCH = 1000


def scan_completed(storage: Path, limit: int = 200_000) -> list[tuple[int, int]]:
    """[(job_id, external_id)] завершённых материалов, лежащих в каталоге хранения."""
    out: list[tuple[int, int]] = []
    root = Path(storage)
    if not root.is_dir():
        return out
    for meta in root.glob("*/*/metadata.json"):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("status") != "completed" or d.get("job_id") is None or not isinstance(d.get("id"), int):
            continue
        out.append((int(d["job_id"]), d["id"]))
        if len(out) >= limit:
            break
    return out


def drop_stale_downloads(journal, storage: Path, older_than_s: float, busy, remove_dir) -> list[int]:
    """Удалить недокачанные файлы (.part), которыми давно никто не занимается: агент погиб или перезапущен, блок ушёл другому
    серверу, и здесь файл больше никогда не понадобится (иначе он занимал бы место вечно). `busy(item_id)` — ID, которым агент
    занят сейчас (его блок у него) — такие не трогаем: загрузка может быть продолжена. Завершённые материалы не затрагиваются."""
    dropped: list[int] = []
    for e in journal.stale(older_than_s):
        if busy(e.item_id):
            continue
        if Path(e.final_path).exists():                  # материал уже завершён: осталась лишь запись журнала
            journal.remove(e.item_id)
            continue
        try:
            remove_dir(Path(storage), e.item_id)
        except OSError:
            continue
        journal.remove(e.item_id)
        dropped.append(e.item_id)
    return dropped


def batches(items: list[tuple[int, int]], size: int = BATCH):
    for i in range(0, len(items), size):
        yield items[i:i + size]
