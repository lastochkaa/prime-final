import sqlite3
from datetime import date, timedelta

import pytest

from prime.history import prepare_history
from prime.pipeline import date_window
from prime.storage import StorageError, Store

START = date(2026, 6, 10)
END = date(2026, 6, 14)


def test_preparation_is_bounded_and_does_not_process_reports(settings, fixture_source):
    result = prepare_history(
        settings,
        START,
        END,
        chunk_days=2,
        source=fixture_source,
    )

    assert result["calendar_days"] == 5
    assert result["fetched_days"] == 5
    assert result["fetched_windows"] == 3
    assert [window.days for window in fixture_source.calls] == [2, 2, 1]

    assert result["processed_reports_before"] == 0
    assert result["processed_reports_after"] == 0
    assert result["replay_before"] == result["replay_after"]
    assert result["quality_checked"] is False

    store = Store(settings.db_path)
    assert store.snapshot(START) is None
    assert store.summary()["runs_by_status"] == {}


def test_repeat_never_contacts_source(settings, fixture_source):
    prepare_history(
        settings,
        START,
        END,
        source=fixture_source,
    )

    class ForbiddenSource:
        def fetch(self, window):
            raise AssertionError("Cached dates were requested again")

        def fetch_subscriptions(self, window):
            raise AssertionError("Cached subscriptions were requested again")

    repeated = prepare_history(
        settings,
        START,
        END,
        source=ForbiddenSource(),
    )

    assert repeated["fetched_days"] == 0
    assert repeated["already_cached_days"] == 5


def test_preparation_never_fetches_fx(settings, fixture_source, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Preparation must not request FX")

    monkeypatch.setattr("prime.fx.fetch_rate", forbidden)

    result = prepare_history(
        settings,
        START,
        END,
        source=fixture_source,
    )

    assert result["coverage_complete"]


def test_failure_preserves_completed_chunks_and_resume_skips_them(
    settings, fixture_source
):
    failure_day = START + timedelta(days=2)

    def interrupted(items):
        if any(item.day >= failure_day for item in items):
            raise TimeoutError("Synthetic source interruption")
        return items

    fixture_source.subscription_transform = interrupted

    with pytest.raises(TimeoutError):
        prepare_history(
            settings,
            START,
            END,
            chunk_days=2,
            source=fixture_source,
        )

    store = Store(settings.db_path)

    assert len(store.subscriptions(START, failure_day)) == 2
    assert store.subscriptions(failure_day, END + timedelta(days=1)) == {}
    assert store.observations(failure_day, END + timedelta(days=1)) == {}

    fixture_source.subscription_transform = lambda items: items

    resumed = prepare_history(
        settings,
        START,
        END,
        chunk_days=2,
        source=fixture_source,
    )

    assert resumed["fetched_days"] == 3
    assert resumed["already_cached_days"] == 2
    assert resumed["processed_reports_after"] == 0


def test_cache_batch_requires_all_sources(settings, fixture_source):
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    window = date_window(START, START + timedelta(days=1))

    observations = fixture_source.fetch(window)
    subscriptions = fixture_source.fetch_subscriptions(window)

    with pytest.raises(StorageError):
        store.cache_sources(observations[:-1], subscriptions)

    assert store.observations(START, START + timedelta(days=1)) == {}


def test_midtransaction_failure_rolls_back_both_source_caches(settings, fixture_source):
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)

    with store.connect() as connection, connection:
        connection.executescript("""
            CREATE TRIGGER injected_subscription_failure
            BEFORE INSERT ON subscription_days
            BEGIN
                SELECT RAISE(ABORT, 'injected');
            END;
        """)

    window = date_window(START, START + timedelta(days=1))

    with pytest.raises(sqlite3.IntegrityError):
        store.cache_sources(
            fixture_source.fetch(window),
            fixture_source.fetch_subscriptions(window),
        )

    assert store.observations(START, START + timedelta(days=1)) == {}
    assert store.subscriptions(START, START + timedelta(days=1)) == {}


@pytest.mark.parametrize(
    "start,end,chunk",
    [
        (date(2025, 1, 5), END, 28),
        (START, date(2026, 8, 31), 28),
        (END, START, 28),
        (START, END, 0),
        (START, END, 32),
    ],
)
def test_invalid_preparation_range_is_rejected(settings, start, end, chunk):
    with pytest.raises(ValueError):
        prepare_history(
            settings,
            start,
            end,
            chunk_days=chunk,
        )
