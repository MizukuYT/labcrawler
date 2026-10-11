import itertools

import pytest

from lc_common.states import (
    ITEM_FINAL, JOB_TRANSITIONS, InvalidTransition, ItemStatus, JobState, apply_event,
    can_item_transition, merge_status,
)

J = JobState


def walk(state, *events):
    for e in events:
        state = apply_event(state, e)
    return state


def test_happy_paths():
    assert walk(J.created, "start") == J.validating
    assert walk(J.created, "start", "validated") == J.running
    assert walk(J.created, "start", "validated", "pause") == J.pausing
    assert walk(J.created, "start", "validated", "pause", "paused_done", "resume") == J.running
    assert walk(J.created, "start", "validated", "stop", "stopped_done") == J.stopped
    assert walk(J.created, "start", "validated", "finish") == J.completed
    assert walk(J.created, "start", "validation_failed") == J.failed


def test_completed_cannot_run_without_restart():
    for ev in ("start", "resume", "validated", "pause"):
        with pytest.raises(InvalidTransition):
            apply_event(J.completed, ev)
    assert apply_event(J.completed, "restart") == J.created


def test_stopped_can_resume_explicitly():
    assert apply_event(J.stopped, "resume") == J.running


def test_every_pair_outside_table_is_invalid():
    events = {e for _, e in JOB_TRANSITIONS}
    for s, e in itertools.product(JobState, events):
        if (s, e) in JOB_TRANSITIONS:
            assert apply_event(s, e) == JOB_TRANSITIONS[(s, e)]
        else:
            with pytest.raises(InvalidTransition):
                apply_event(s, e)


def test_item_status_list_matches_spec():
    assert [s.value for s in ItemStatus] == [
        "pending", "checking", "not_found", "found", "download_queued", "downloading",
        "completed", "skipped", "forbidden", "rate_limited", "retry_wait", "failed", "cancelled",
    ]
    assert len(ItemStatus) == 13


def test_item_transitions():
    S = ItemStatus
    assert can_item_transition(S.pending, S.checking)
    assert can_item_transition(S.found, S.download_queued)
    assert can_item_transition(S.downloading, S.completed)
    assert not can_item_transition(S.completed, S.pending)
    assert not can_item_transition(S.not_found, S.checking)
    assert can_item_transition(S.failed, S.pending)  # повтор ошибочных


def test_merge_status_idempotent_and_monotonic():
    S = ItemStatus
    assert merge_status(None, S.found) == S.found
    assert merge_status(S.completed, S.found) == S.completed
    assert merge_status(S.completed, S.failed) == S.completed
    assert merge_status(S.not_found, S.checking) == S.not_found
    assert merge_status(S.failed, S.completed) == S.completed  # успешный повтор
    assert merge_status(S.found, S.downloading) == S.downloading
    for s in ITEM_FINAL:
        assert merge_status(s, s) == s  # повторная отправка не меняет результат
