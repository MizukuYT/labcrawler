"""Режим высокой доступности координатора (раздел 24).

Несколько экземпляров координатора работают с одной PostgreSQL и стоят за балансировщиком (Caddy):
* API без состояния обслуживает любой экземпляр: сессии — подписанные cookie с общим секретом, всё состояние в БД,
  выдача блоков сериализуется блокировками строк БД;
* фоновые процессы (возврат аренд, предупреждения, автомасштабирование, контроллер пропускной способности,
  уведомления, прогноз) выполняет ровно один экземпляр — лидер. Лидер выбирается консультативной блокировкой
  PostgreSQL (`pg_try_advisory_lock`) на выделенном соединении: при падении лидера соединение закрывается, блокировка
  освобождается, и другой экземпляр становится лидером за один период проверки (по умолчанию 3 с).
"""
from __future__ import annotations

import threading
import weakref
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_coordinator import db, models as m

log = get_logger(component="ha")
LOCK_KEY = 0x4C43_4841_0001        # «LCHA»


def _close_for_real(conn: Connection) -> None:
    """Физически закрыть соединение (а не вернуть в пул): сессионная блокировка живёт, пока жива сессия."""
    try:
        conn.invalidate()
        conn.close()
    except Exception:  # noqa: BLE001
        pass


class Cluster:
    def __init__(self, node_id: str, url: str | None = None, version: str = "1.0.0"):
        self.node_id, self.url, self.version = node_id, url, version
        self.started = datetime.now(timezone.utc)
        self._conn: Connection | None = None
        self._leader = False
        self._lock = threading.Lock()
        self.leader_since: datetime | None = None
        self.transitions = 0
        self._closed = False
        self._finalizer: weakref.finalize | None = None

    @property
    def is_leader(self) -> bool:
        return self._leader

    # ------------------------------------------------------------------ выборы

    def tick(self) -> bool:
        """Один шаг: удержать лидерство либо попытаться его получить; обновить запись узла. Возвращает is_leader."""
        with self._lock:
            if self._closed:                 # узел остановлен: не участвуем в выборах (запоздавший тик не должен вернуть лидерство)
                return False
            was = self._leader
            self._leader = self._elect()
            if self._leader != was:
                self.transitions += 1
                self.leader_since = datetime.now(timezone.utc) if self._leader else None
                log.info("лидерство %s" % ("получено" if self._leader else "потеряно"), op="ha.leader",
                         result="leader" if self._leader else "follower", node=self.node_id)
        if self._closed:
            return False
        try:
            self._heartbeat()
        except Exception as e:  # noqa: BLE001 — недоступность БД обрабатывается при следующем шаге
            log.warning("не удалось обновить запись узла", op="ha.heartbeat", error_code=type(e).__name__)
        return self._leader

    def _elect(self) -> bool:
        try:
            if self._conn is not None:
                self._conn.execute(text("SELECT 1"))            # соединение живо => блокировка (сессионная) удержана
                return True
        except Exception:  # noqa: BLE001
            self._drop_conn()
        try:
            conn = db.get_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
        except Exception:  # noqa: BLE001
            return False
        try:
            got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar())
        except Exception:  # noqa: BLE001
            conn.close()
            return False
        if got:
            self._conn = conn
            self._finalizer = weakref.finalize(self, _close_for_real, conn)     # объект потерян — лидерство снимается
            return True
        conn.close()                 # блокировку не получили — соединение безопасно вернуть в пул
        return False

    def _drop_conn(self) -> None:
        c, self._conn = self._conn, None
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        if c is not None:
            try:        # сессионная блокировка живёт, пока жива сессия: возврат в пул её не снимает
                c.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
            except Exception:  # noqa: BLE001
                pass
            _close_for_real(c)

    def _heartbeat(self) -> None:
        with db.session_scope() as s:
            now = s.scalar(select(func.clock_timestamp()))
            stmt = pg_insert(m.CoordinatorNode).values(
                node_id=self.node_id, url=self.url, version=self.version, started_at=self.started, last_seen=now,
                is_leader=self._leader, leader_since=self.leader_since)
            s.execute(stmt.on_conflict_do_update(index_elements=[m.CoordinatorNode.node_id], set_={
                "last_seen": now, "is_leader": self._leader, "url": self.url, "version": self.version,
                "leader_since": self.leader_since}))
            if self._leader:       # исчезнувшие узлы не должны оставаться «лидерами» в списке
                s.execute(m.CoordinatorNode.__table__.update().where(
                    m.CoordinatorNode.node_id != self.node_id, m.CoordinatorNode.is_leader.is_(True)
                ).values(is_leader=False))
                s.execute(delete(m.CoordinatorNode).where(m.CoordinatorNode.last_seen < now - timedelta(hours=1)))

    def resign(self) -> None:
        """Корректное завершение: освободить блокировку сразу, не дожидаясь закрытия процесса."""
        with self._lock:
            self._closed = True
            self._leader = False
            self._drop_conn()
        try:
            with db.session_scope() as s:
                s.execute(delete(m.CoordinatorNode).where(m.CoordinatorNode.node_id == self.node_id))
        except Exception:  # noqa: BLE001
            pass


def list_nodes(s: Session, alive_s: float = 15.0) -> list[dict]:
    now = s.scalar(select(func.clock_timestamp()))
    out = []
    for n in s.scalars(select(m.CoordinatorNode).order_by(m.CoordinatorNode.node_id)):
        age = (now - n.last_seen).total_seconds()
        out.append({"node_id": n.node_id, "url": n.url, "version": n.version, "started_at": n.started_at,
                    "last_seen": n.last_seen, "age_s": age, "alive": age <= alive_s,
                    "is_leader": bool(n.is_leader and age <= alive_s), "leader_since": n.leader_since})
    return out

