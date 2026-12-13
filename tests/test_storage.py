import sqlite3
from datetime import date, timedelta

import pytest

from prime.storage import StorageError, Store

START = date(2026, 2, 1)


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "data" / "monitor.sqlite3")
    result.initialize(START)
    return result


def test_initialization_is_repeatable_and_does_not_reset_cursor(store):
    run = store.start_run(START, "replay")
    store.complete_run(run, {"revenue_kopecks": 100})
    store.initialize(date(2026, 3, 1))
    assert store.next_report_date() == START + timedelta(days=1)


def test_repeated_report_replaces_snapshot_without_duplicate_days(store):
    first = store.start_run(START, "report")
    store.complete_run(first, {"revenue_kopecks": 100})
    second = store.start_run(START, "report")
    store.complete_run(second, {"revenue_kopecks": 200})
    assert store.snapshot(START) == {"revenue_kopecks": 200}
    assert store.summary()["processed_days"] == 1
    assert store.summary()["runs_by_status"] == {"succeeded": 2}
    assert store.next_report_date() == START


def test_replay_advances_only_after_completed_processing(store):
    run = store.start_run(START, "replay")
    assert store.next_report_date() == START
    assert store.snapshot(START) is None
    store.complete_run(run, {"quality": "ok"})
    assert store.next_report_date() == START + timedelta(days=1)


def test_failed_run_keeps_cursor_and_can_be_retried(store):
    run = store.start_run(START, "replay")
    store.fail_run(run, RuntimeError("password=must-not-be-saved"))
    assert store.next_report_date() == START
    assert store.snapshot(START) is None
    retry = store.start_run(START, "replay")
    store.complete_run(retry, {"quality": "ok"})
    assert store.next_report_date() == START + timedelta(days=1)
    with store.connect() as connection:
        row = connection.execute(
            "SELECT error_type FROM runs WHERE run_id = ?", (run,)
        ).fetchone()
        assert row["error_type"] == "RuntimeError"


def test_replay_cannot_skip_a_date(store):
    skipped = START + timedelta(days=1)
    run = store.start_run(skipped, "replay")
    with pytest.raises(StorageError, match="next unprocessed"):
        store.complete_run(run, {"quality": "ok"})
    assert store.next_report_date() == START
    assert store.snapshot(skipped) is None


def test_quality_warning_is_a_processed_day_not_an_infinite_retry(store):
    run = store.start_run(START, "replay")
    store.complete_run(run, {"quality": "missing_payments"}, degraded=True)
    assert store.next_report_date() == START + timedelta(days=1)
    assert store.summary()["runs_by_status"] == {"degraded": 1}


def test_backfill_does_not_move_replay(store):
    run = store.start_run(START + timedelta(days=10), "backfill")
    store.complete_run(run, {"quality": "ok"})
    assert store.next_report_date() == START


def test_exception_midway_rolls_back_snapshot_day_and_cursor(store):
    # Emulate a write failure after the first INSERT, not just before processing.
    with store.connect() as connection, connection:
        connection.executescript("""
            CREATE TRIGGER injected_failure
            BEFORE INSERT ON report_snapshots
            BEGIN
                SELECT RAISE(ABORT, 'injected storage failure');
            END;
        """)
    run = store.start_run(START, "replay")
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        store.complete_run(run, {"quality": "ok"})
    assert store.snapshot(START) is None
    assert store.summary()["processed_days"] == 0
    assert store.summary()["runs_by_status"] == {"running": 1}
    assert store.next_report_date() == START


def test_invalid_json_never_commits_partial_results(store):
    run = store.start_run(START, "replay")
    with pytest.raises(ValueError):
        store.complete_run(run, {"revenue": float("nan")})
    assert store.snapshot(START) is None
    assert store.next_report_date() == START


def test_completed_run_cannot_be_overwritten_or_marked_failed(store):
    run = store.start_run(START, "report")
    store.complete_run(run, {"quality": "ok"})
    with pytest.raises(StorageError):
        store.complete_run(run, {"quality": "changed"})
    with pytest.raises(StorageError):
        store.fail_run(run, RuntimeError())
    assert store.snapshot(START) == {"quality": "ok"}
