"""Локальный журнал незавершённых загрузок агента: переживает перезапуск (раздел 5.2, 13).

Для докачки хранится контрольная точка проверенной части временного файла: ETag источника, число байт
и SHA-256 этого префикса. Продолжать разрешено только проверенный префикс.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class JournalEntry:
    item_id: int
    plan: dict
    meta: dict
    part_path: str
    final_path: str
    status: str
    etag: str | None = None
    bytes_ok: int = 0
    sha: str | None = None   # SHA-256 первых bytes_ok байт временного файла


_COLS = "item_id,plan,meta,part_path,final_path,status,etag,bytes_ok,sha"


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS downloads (item_id INTEGER PRIMARY KEY, plan TEXT, meta TEXT,"
            " part_path TEXT, final_path TEXT, status TEXT, updated REAL, etag TEXT,"
            " bytes_ok INTEGER DEFAULT 0, sha TEXT)")
        self._db.commit()

    def put(self, item_id: int, plan: dict, meta: dict, part_path: str, final_path: str,
            status: str = "downloading") -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO downloads (item_id,plan,meta,part_path,final_path,status,updated) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(item_id) DO UPDATE SET plan=excluded.plan, meta=excluded.meta,"
                " part_path=excluded.part_path, final_path=excluded.final_path, status=excluded.status,"
                " updated=excluded.updated",
                (item_id, json.dumps(plan), json.dumps(meta, default=str), part_path, final_path, status, time.time()))
            self._db.commit()

    def set_checkpoint(self, item_id: int, etag: str | None, bytes_ok: int, sha: str | None) -> None:
        with self._lock:
            self._db.execute("UPDATE downloads SET etag=?, bytes_ok=?, sha=?, updated=? WHERE item_id=?",
                             (etag, bytes_ok, sha, time.time(), item_id))
            self._db.commit()

    def clear_checkpoint(self, item_id: int) -> None:
        self.set_checkpoint(item_id, None, 0, None)

    def set_status(self, item_id: int, status: str) -> None:
        with self._lock:
            self._db.execute("UPDATE downloads SET status=?, updated=? WHERE item_id=?", (status, time.time(), item_id))
            self._db.commit()

    def remove(self, item_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM downloads WHERE item_id=?", (item_id,))
            self._db.commit()

    def get(self, item_id: int) -> JournalEntry | None:
        with self._lock:
            r = self._db.execute(f"SELECT {_COLS} FROM downloads WHERE item_id=?", (item_id,)).fetchone()
        return self._row(r) if r else None

    def pending(self) -> list[JournalEntry]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_COLS} FROM downloads WHERE status IN ('downloading','paused') ORDER BY item_id").fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(r) -> JournalEntry:
        return JournalEntry(r[0], json.loads(r[1]), json.loads(r[2]), r[3], r[4], r[5], r[6], r[7] or 0, r[8])

    def close(self) -> None:
        with self._lock:
            self._db.close()
