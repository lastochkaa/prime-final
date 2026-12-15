import os
import subprocess
import sys
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from prime.locking import ConcurrentRun, calculation_lock
from prime.pipeline import CacheMiss, generate_report
from prime.runner import backfill, replay
from prime.storage import Store

START = date(2026, 6, 10)


@pytest.fixture
def ready(settings):
    return replace(
        settings, replay_start=START, telegram_token="secret", telegram_chat_id="123"
    )


def test_replay_advances_one_day_and_records_mode(ready, fixture_source):
    result = replay(ready, source=fixture_source)
    assert result["report_date"] == START.isoformat()
    assert result["next_report_date"] == "2026-06-11"
    store = Store(ready.db_path)
    with store.connect() as connection:
        assert connection.execute("SELECT mode FROM runs").fetchone()[0] == "replay"
    assert (ready.project_dir / "reports/generated/2026-06-10.md").exists()
    replay(ready, source=fixture_source)
    assert store.next_report_date() == START + timedelta(days=2)


def test_replay_failure_keeps_cursor_and_retry_uses_same_day(ready, fixture_source):
    with pytest.raises(CacheMiss):
        replay(ready, offline=True)
    assert Store(ready.db_path).next_report_date() == START
    result = replay(ready, source=fixture_source)
    assert result["report_date"] == START.isoformat()


def test_backfill_is_inclusive_preserves_cursor_and_never_sends(ready, fixture_source):
    result = backfill(ready, START, START + timedelta(days=2), source=fixture_source)
    assert len(result["reports"]) == 3
    store = Store(ready.db_path)
    assert store.next_report_date() == START
    assert store.pending_replay_delivery() is None
    with store.connect() as connection:
        assert {
            row[0] for row in connection.execute("SELECT DISTINCT mode FROM runs")
        } == {"backfill"}
        assert (
            connection.execute("SELECT COUNT(*) FROM telegram_deliveries").fetchone()[0]
            == 0
        )


def test_cli_replay_and_backfill_use_cached_sources_without_sending(
    ready, fixture_source
):
    import json

    from test_cli import invoke

    (ready.project_dir / ".env").write_text(
        "PRIME_REPLAY_START=2026-06-10\n", encoding="utf-8"
    )
    generate_report(ready, START, source=fixture_source)
    result = invoke(ready.project_dir, "replay", "--offline")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["next_report_date"] == "2026-06-11"
    result = invoke(
        ready.project_dir,
        "backfill",
        "--start",
        START.isoformat(),
        "--end",
        START.isoformat(),
        "--offline",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["telegram_sent"] is False
    assert Store(ready.db_path).next_report_date() == START + timedelta(days=1)


def test_backfill_stops_at_error_preserving_completed_days(ready, fixture_source):
    original = fixture_source.fetch

    def fetch(window):
        if window.start.date() >= START:
            raise RuntimeError("injected")
        return original(window)

    fixture_source.fetch = fetch
    with pytest.raises(RuntimeError):
        backfill(ready, START, START + timedelta(days=2), source=fixture_source)
    store = Store(ready.db_path)
    assert store.snapshot(START)
    assert store.snapshot(START + timedelta(days=1)) is None
    assert store.next_report_date() == START


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (START, START - timedelta(days=1)),
        (date(2024, 1, 1), START),
        (START, date(2026, 9, 1)),
    ],
)
def test_invalid_backfill_does_not_initialize_storage(ready, start, end):
    with pytest.raises(ValueError):
        backfill(ready, start, end)
    assert not ready.db_path.exists()


def test_end_of_history_is_clean_noop(ready):
    settings = replace(ready, replay_start=ready.history_end + timedelta(days=1))
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    run = store.start_run(settings.replay_start, "replay")
    store.complete_run(run, {})
    assert replay(settings)["status"] == "history_complete"
    assert store.summary()["processed_days"] == 1


def test_pending_delivery_retries_without_recalculation_or_advancement(
    ready, fixture_source
):
    client = Mock()
    client.send.return_value = {"status": "failed", "error_type": "ConnectTimeout"}
    first = replay(ready, send=True, source=fixture_source, client=client)
    assert first["status"] == "delivery_pending"
    store = Store(ready.db_path)
    before = store.summary()
    assert before["next_report_date"] == "2026-06-11"
    assert replay(ready)["status"] == "delivery_pending"
    assert (
        replay(ready, send=True, namespace="production")["status"] == "delivery_pending"
    )
    client.send.return_value = {"status": "sent", "message_id": 1}
    resumed = replay(ready, send=True, client=client)
    assert resumed["resumed_delivery"]
    assert resumed["report_date"] == START.isoformat()
    after = store.summary()
    assert after["next_report_date"] == before["next_report_date"]
    assert after["runs_by_status"] == before["runs_by_status"]
    assert after["processed_days"] == before["processed_days"]
    assert store.pending_replay_delivery() is None


def test_unknown_delivery_stays_blocked_and_snapshot_is_protected(
    ready, fixture_source
):
    client = Mock()
    client.send.return_value = {"status": "unknown", "error_type": "NetworkError"}
    replay(ready, send=True, source=fixture_source, client=client)
    replay(ready, send=True, client=client)
    assert client.send.call_count == 1
    with pytest.raises(ValueError, match="pending"):
        backfill(ready, START, START, offline=True)
    with pytest.raises(ValueError, match="pending"):
        generate_report(ready, START, offline=True)


def test_outbox_commit_survives_crash_before_transport(
    ready, fixture_source, monkeypatch
):
    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("prime.runner.deliver_report", crash)
    with pytest.raises(KeyboardInterrupt):
        replay(ready, send=True, source=fixture_source)
    store = Store(ready.db_path)
    assert store.pending_replay_delivery()["report_date"] == START.isoformat()
    assert store.next_report_date() == START + timedelta(days=1)


def test_interrupted_calculation_is_recovered_after_lock_release(ready, fixture_source):
    store = Store(ready.db_path)
    store.initialize(START)
    abandoned = store.start_run(START, "replay")
    replay(ready, source=fixture_source)
    with store.connect() as connection:
        row = connection.execute(
            "SELECT status, error_type FROM runs WHERE run_id = ?", (abandoned,)
        ).fetchone()
    assert tuple(row) == ("failed", "InterruptedRun")


def test_lock_blocks_other_commands_and_releases_after_exception(ready):
    with calculation_lock(ready.db_path):
        with pytest.raises(ConcurrentRun):
            replay(ready, offline=True)
        with pytest.raises(ConcurrentRun):
            backfill(ready, START, START, offline=True)
        with pytest.raises(ConcurrentRun):
            generate_report(ready, START, offline=True)
    with pytest.raises(CacheMiss):
        replay(ready, offline=True)


def test_os_lock_is_released_when_child_process_exits(ready):
    program = (
        "from pathlib import Path\n"
        "from prime.locking import calculation_lock\n"
        "import os, sys\n"
        "with calculation_lock(Path(sys.argv[1])):\n"
        "    os._exit(0)\n"
    )
    subprocess.run(
        [sys.executable, "-c", program, str(ready.db_path)],
        check=True,
        env=os.environ.copy(),
        timeout=20,
    )
    with calculation_lock(ready.db_path):
        pass


def test_offline_send_rejected_before_storage(ready):
    with pytest.raises(ValueError):
        replay(ready, offline=True, send=True)
    assert not ready.db_path.exists()


def test_export_failure_does_not_advance_replay(ready, fixture_source, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr("prime.pipeline.export_report", fail)
    with pytest.raises(OSError):
        replay(ready, source=fixture_source)
    store = Store(ready.db_path)
    assert store.next_report_date() == START
    assert store.snapshot(START) is None
    assert store.summary()["runs_by_status"] == {"failed": 1}


def test_outbox_and_cursor_roll_back_together_on_snapshot_failure(
    ready, fixture_source
):
    store = Store(ready.db_path)
    store.initialize(START)
    with store.connect() as connection:
        connection.executescript("""
            CREATE TRIGGER injected_failure BEFORE INSERT ON report_snapshots
            BEGIN SELECT RAISE(ABORT, 'injected'); END;
        """)
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        replay(ready, send=True, source=fixture_source)
    assert store.next_report_date() == START
    assert store.pending_replay_delivery() is None
