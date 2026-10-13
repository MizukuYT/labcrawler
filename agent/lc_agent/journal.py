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
        self._db.execute(      # индекс файлов по SHA-256 для локальной дедупликации (раздел 24)
            "CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT, size INTEGER, path TEXT, PRIMARY KEY (sha256, size))")
        self._db.execute(      # очередь репликации: переживает перезапуск агента
            "CREATE TABLE IF NOT EXISTS replication (item_id INTEGER PRIMARY KEY, job_id INTEGER, path TEXT,"
            " state TEXT, attempts INTEGER DEFAULT 0, error TEXT, updated REAL)")
        self._db.commit()

    # ------------------------------------------------------------- блобы (дедупликация)
    def blob_get(self, sha256: str, size: int) -> str | None:
        with self._lock:
            r = self._db.execute("SELECT path FROM blobs WHERE sha256=? AND size=?", (sha256, size)).fetchone()
        return r[0] if r else None

    def blob_put(self, sha256: str, size: int, path: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO blobs (sha256,size,path) VALUES (?,?,?)", (sha256, size, path))
            self._db.commit()

    def blob_remove(self, sha256: str, size: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM blobs WHERE sha256=? AND size=?", (sha256, size))
            self._db.commit()

    # ------------------------------------------------------------- очередь репликации
    def repl_put(self, item_id: int, job_id: int, path: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO replication (item_id,job_id,path,state,updated) VALUES (?,?,?,'pending',?)"
                " ON CONFLICT(item_id) DO UPDATE SET job_id=excluded.job_id, path=excluded.path, state='pending',"
                " updated=excluded.updated", (item_id, job_id, path, time.time()))
            self._db.commit()

    def repl_set(self, item_id: int, state: str, error: str | None = None, bump: bool = False) -> None:
        with self._lock:
            self._db.execute("UPDATE replication SET state=?, error=?, attempts=attempts+?, updated=? WHERE item_id=?",
                             (state, error, 1 if bump else 0, time.time(), item_id))
            self._db.commit()

    def repl_pending(self) -> list[tuple[int, int, str, int]]:
        with self._lock:
            return list(self._db.execute(
                "SELECT item_id, job_id, path, attempts FROM replication WHERE state='pending' ORDER BY item_id"))

    def repl_counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._db.execute("SELECT state, COUNT(*) FROM replication GROUP BY state"))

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

    def stale(self, older_than_s: float) -> list[JournalEntry]:
        """Недокачанные загрузки, к которым не прикасались дольше older_than_s секунд."""
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_COLS} FROM downloads WHERE status IN ('downloading','paused') AND updated < ? ORDER BY item_id",
                (time.time() - older_than_s,)).fetchall()
        return [self._row(r) for r in rows]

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
