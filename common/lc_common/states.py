"""Статусы идентификаторов (раздел 7), блоков и автомат состояний задания (раздел 19)."""
from __future__ import annotations

from enum import Enum


class InvalidTransition(ValueError):
    pass


class JobState(str, Enum):
    created = "created"
    validating = "validating"
    running = "running"
    pausing = "pausing"
    paused = "paused"
    stopping = "stopping"
    stopped = "stopped"
    completed = "completed"
    failed = "failed"

    def __str__(self) -> str:
        return self.value


class ItemStatus(str, Enum):
    pending = "pending"
    checking = "checking"
    not_found = "not_found"
    found = "found"
    download_queued = "download_queued"
    downloading = "downloading"
    completed = "completed"
    skipped = "skipped"
    forbidden = "forbidden"
    rate_limited = "rate_limited"
    retry_wait = "retry_wait"
    failed = "failed"
    cancelled = "cancelled"

    def __str__(self) -> str:
        return self.value


class ChunkStatus(str, Enum):
    queued = "queued"
    leased = "leased"
    done = "done"
    failed = "failed"

    def __str__(self) -> str:
        return self.value


J, S = JobState, ItemStatus

# (состояние, событие) -> новое состояние
JOB_TRANSITIONS: dict[tuple[JobState, str], JobState] = {
    (J.created, "start"): J.validating,
    (J.validating, "validated"): J.running,
    (J.validating, "validation_failed"): J.failed,
    (J.running, "pause"): J.pausing,
    (J.pausing, "paused_done"): J.paused,
    (J.paused, "resume"): J.running,
    (J.running, "stop"): J.stopping,
    (J.pausing, "stop"): J.stopping,
    (J.paused, "stop"): J.stopping,
    (J.stopping, "stopped_done"): J.stopped,
    # остановленное задание сохраняет контрольные точки и может быть возобновлено явно
    (J.stopped, "resume"): J.running,
    (J.running, "finish"): J.completed,
    (J.running, "fail"): J.failed,
    (J.pausing, "fail"): J.failed,
    (J.stopping, "fail"): J.failed,
    # явная операция перезапуска = новая попытка (job_attempt)
    (J.completed, "restart"): J.created,
    (J.failed, "restart"): J.created,
    (J.stopped, "restart"): J.created,
    # явная операция «повторить ошибочные» разрешает завершённому заданию снова работать
    (J.completed, "retry"): J.running,
}

TERMINAL = frozenset({J.stopped, J.completed, J.failed})
ITEM_FINAL = frozenset({S.not_found, S.completed, S.skipped, S.forbidden, S.failed, S.cancelled})


def apply_event(state: JobState, event: str) -> JobState:
    try:
        return JOB_TRANSITIONS[(JobState(state), event)]
    except KeyError:
        raise InvalidTransition(f"событие {event!r} недопустимо в состоянии {state}") from None


ITEM_TRANSITIONS: dict[ItemStatus, frozenset[ItemStatus]] = {
    S.pending: frozenset({S.checking, S.cancelled}),
    S.checking: frozenset({S.not_found, S.found, S.forbidden, S.rate_limited, S.retry_wait,
                           S.failed, S.skipped, S.cancelled, S.pending}),
    S.found: frozenset({S.download_queued, S.skipped, S.cancelled}),
    S.download_queued: frozenset({S.downloading, S.skipped, S.cancelled}),
    S.downloading: frozenset({S.completed, S.retry_wait, S.failed, S.cancelled, S.download_queued}),
    S.rate_limited: frozenset({S.retry_wait, S.pending, S.checking, S.cancelled}),
    S.retry_wait: frozenset({S.checking, S.download_queued, S.failed, S.cancelled}),
    # финальные статусы покидаются только явным «повтором ошибочных» (-> pending)
    S.failed: frozenset({S.pending}),
    S.cancelled: frozenset({S.pending}),
    S.forbidden: frozenset(),
    S.not_found: frozenset(),
    S.skipped: frozenset(),
    S.completed: frozenset(),
}


def can_item_transition(old: ItemStatus, new: ItemStatus) -> bool:
    return old == new or new in ITEM_TRANSITIONS[ItemStatus(old)]


def merge_status(old: ItemStatus | None, new: ItemStatus) -> ItemStatus:
    """Правило идемпотентного сохранения: запоздалое/повторное сообщение не откатывает прогресс.

    - completed никогда не заменяется;
    - финальный статус не заменяется нефинальным;
    - иначе побеждает новый.
    """
    if old is None:
        return new
    old, new = ItemStatus(old), ItemStatus(new)
    if old == ItemStatus.completed:
        return old
    if old in ITEM_FINAL and new not in ITEM_FINAL:
        return old
    return new
