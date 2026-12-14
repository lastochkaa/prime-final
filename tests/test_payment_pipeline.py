import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from prime.metrics import payment_metrics
from prime.models import PAYMENT_FIELDS, SOURCES
from prime.pipeline import CacheMiss, date_window, generate_report, missing_ranges
from prime.quality import check_day
from prime.reports import write_report
from prime.storage import Store

REPORT_DAY = date(2026, 6, 10)
EVENT_DAY = REPORT_DAY - timedelta(days=1)


def transform_day(source, day, transform):
    source.transform = lambda items: [
        transform(item) if item.source == "payments" and item.day == day else item
        for item in items
    ]


def test_normal_report_has_exact_day_and_weighted_week_metrics(
    settings, fixture_source
):
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert result["status"] == "succeeded"
    assert result["data_mode"] == "postgres"
    assert len(fixture_source.calls) == 1
    assert fixture_source.calls[0].days == 42
    day = result["periods"]["day"]["metrics"]
    week = result["periods"]["week"]["metrics"]
    assert day["revenue_kopecks"] == 2700000
    assert day["average_payment_rub"] == "300.00"
    assert day["failed_attempt_share"] == "0.080000"
    assert week["revenue_kopecks"] == 7 * day["revenue_kopecks"]
    assert week["successful_payments"] == 630
    assert all(item["status"] == "ok" for item in result["quality"])


def test_repeat_uses_cache_and_next_day_fetches_only_one_new_day(
    settings, fixture_source
):
    first = generate_report(settings, REPORT_DAY, source=fixture_source)
    repeated = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert len(fixture_source.calls) == 1
    assert first["periods"] == repeated["periods"]
    assert repeated["data_mode"] == "cache"
    generate_report(settings, REPORT_DAY + timedelta(days=1), source=fixture_source)
    assert len(fixture_source.calls) == 2
    assert fixture_source.calls[-1].days == 1
    assert fixture_source.calls[-1].start.date() == REPORT_DAY
    store = Store(settings.db_path)
    assert store.summary()["processed_days"] == 2
    assert store.next_report_date() == settings.replay_start


def test_offline_uses_saved_evidence_without_touching_source(settings, fixture_source):
    first = generate_report(settings, REPORT_DAY, source=fixture_source)

    class ForbiddenSource:
        def fetch(self, window):
            raise AssertionError("Offline must not query a source")

    offline = generate_report(
        settings, REPORT_DAY, offline=True, source=ForbiddenSource()
    )
    assert offline["data_mode"] == "offline"
    assert offline["periods"] == first["periods"]


def test_offline_without_full_context_does_not_publish_a_zero_report(settings):
    with pytest.raises(CacheMiss):
        generate_report(settings, REPORT_DAY, offline=True)
    store = Store(settings.db_path)
    assert store.snapshot(REPORT_DAY) is None
    assert store.summary()["runs_by_status"] == {"failed": 1}


def test_missing_payment_day_is_not_zero_revenue(settings, fixture_source):
    transform_day(
        fixture_source,
        EVENT_DAY,
        lambda item: replace(
            item,
            event_count=0,
            first_event=None,
            last_event=None,
            fields=dict.fromkeys(PAYMENT_FIELDS, 0),
        ),
    )
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert result["status"] == "degraded"
    assert result["periods"]["day"]["metrics"]["revenue_kopecks"] is None
    assert result["periods"]["week"]["metrics"]["revenue_kopecks"] is None
    assert result["periods"]["previous_week"]["reliable"]
    assert "No payment events observed" in result["markdown"]
    assert "revenue fell" not in result["markdown"]


def test_all_failed_attempts_are_a_real_zero_with_undefined_average(
    settings, fixture_source
):
    def all_failed(item):
        fields = {
            **item.fields,
            "successful": 0,
            "failed": 100,
            "refunded": 0,
            "revenue_kopecks": 0,
        }
        return replace(item, fields=fields)

    transform_day(fixture_source, EVENT_DAY, all_failed)
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = result["periods"]["day"]
    assert day["reliable"]
    assert day["metrics"]["revenue_kopecks"] == 0
    assert day["metrics"]["average_payment_rub"] is None
    assert day["metrics"]["failed_attempt_share"] == "1.000000"


def test_half_day_and_missing_related_streams_block_business_metrics(
    settings, fixture_source
):
    def incomplete(items):
        result = []
        for item in items:
            if item.day == EVENT_DAY:
                if item.source == "payments":
                    item = replace(
                        item,
                        last_event=datetime(
                            EVENT_DAY.year,
                            EVENT_DAY.month,
                            EVENT_DAY.day,
                            11,
                            tzinfo=UTC,
                        ),
                    )
                elif item.source in ("transactions", "service_usage"):
                    item = replace(
                        item, event_count=0, first_event=None, last_event=None
                    )
            result.append(item)
        return result

    fixture_source.transform = incomplete
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert result["periods"]["day"]["metrics"]["revenue_kopecks"] is None
    problems = {
        item["code"]
        for item in result["quality"]
        if item["day"] == EVENT_DAY.isoformat() and item["status"] == "error"
    }
    assert {"payment_time_coverage", "related_sources_present"} <= problems


@pytest.mark.parametrize(
    "change,code",
    [
        ({"invalid_amounts": 1}, "payment_amounts_valid"),
        ({"invalid_statuses": 1}, "payment_statuses_valid"),
        ({"successful": 89}, "payment_count_consistency"),
    ],
)
def test_invalid_payment_values_block_metrics(settings, fixture_source, change, code):
    transform_day(
        fixture_source,
        EVENT_DAY,
        lambda item: replace(item, fields={**item.fields, **change}),
    )
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert result["periods"]["day"]["metrics"]["revenue_kopecks"] is None
    assert any(
        item["code"] == code and item["blocks_metrics"] for item in result["quality"]
    )


def test_low_volume_alone_is_not_claimed_to_be_a_broken_export(
    settings, fixture_source
):
    transform_day(
        fixture_source,
        EVENT_DAY,
        lambda item: replace(
            item,
            event_count=20,
            fields={
                **item.fields,
                "successful": 18,
                "failed": 2,
                "refunded": 0,
                "revenue_kopecks": 540000,
            },
        ),
    )
    result = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert result["periods"]["day"]["reliable"]
    finding = next(
        item
        for item in result["quality"]
        if item["day"] == EVENT_DAY.isoformat() and item["code"] == "payment_volume"
    )
    assert finding["status"] == "warning"
    assert not finding["blocks_metrics"]


def test_volume_baseline_excludes_current_day_and_uses_same_weekday(
    settings, fixture_source
):
    window = date_window(REPORT_DAY - timedelta(days=42), REPORT_DAY)
    observations = {
        (item.source, item.day): item for item in fixture_source.fetch(window)
    }
    original = observations[("payments", EVENT_DAY)]
    observations[("payments", EVENT_DAY)] = replace(
        original, event_count=999999, fields={**original.fields, "successful": 999989}
    )
    checks = check_day(EVENT_DAY, observations, settings)
    volume = next(item for item in checks if item.code == "payment_volume")
    assert "historical median: 100" in volume.detail


def test_temporal_coverage_uses_utc_not_timestamp_display_timezone(
    settings, fixture_source
):
    items = fixture_source.fetch(date_window(EVENT_DAY, REPORT_DAY))
    observations = {(item.source, item.day): item for item in items}
    payment = observations[("payments", EVENT_DAY)]
    tz = timezone(timedelta(hours=3))
    observations[("payments", EVENT_DAY)] = replace(
        payment,
        last_event=datetime(
            EVENT_DAY.year, EVENT_DAY.month, EVENT_DAY.day, 19, tzinfo=tz
        ),
    )
    check = next(
        item
        for item in check_day(EVENT_DAY, observations, settings)
        if item.code == "payment_time_coverage"
    )
    assert check.status == "error"  # 19:00 UTC+3 is only 16:00 UTC.


def test_weekly_ratios_use_totals_not_average_of_daily_ratios(settings, fixture_source):
    window = date_window(EVENT_DAY - timedelta(days=1), REPORT_DAY)
    items = fixture_source.fetch(window)
    observations = {(item.source, item.day): item for item in items}
    old = observations[("payments", EVENT_DAY)]
    observations[("payments", EVENT_DAY)] = replace(
        old,
        event_count=10,
        fields={
            **old.fields,
            "successful": 5,
            "failed": 5,
            "refunded": 0,
            "revenue_kopecks": 100000,
        },
    )
    metrics = payment_metrics(window, observations, [])["metrics"]
    assert metrics["successful_payments"] == 95
    assert metrics["average_payment_rub"] == "294.74"
    assert metrics["failed_attempt_share"] == "0.118182"


def test_early_history_does_not_turn_partial_week_into_complete_week(
    settings, fixture_source
):
    result = generate_report(settings, date(2025, 1, 7), source=fixture_source)
    assert result["periods"]["day"]["reliable"]
    assert not result["periods"]["week"]["reliable"]
    assert result["periods"]["week"]["usable_days"] == 1
    assert result["periods"]["week"]["metrics"]["revenue_kopecks"] is None


def test_source_failure_preserves_previous_snapshot_and_cache(settings, fixture_source):
    first = generate_report(settings, REPORT_DAY, source=fixture_source)
    store = Store(settings.db_path)
    before = store.observations(REPORT_DAY - timedelta(days=42), REPORT_DAY)

    class BrokenSource:
        def fetch(self, window):
            raise TimeoutError("password=do-not-persist")

    with pytest.raises(TimeoutError):
        generate_report(settings, REPORT_DAY, refresh=True, source=BrokenSource())
    assert store.snapshot(REPORT_DAY) == first
    assert store.observations(REPORT_DAY - timedelta(days=42), REPORT_DAY) == before
    assert store.summary()["runs_by_status"] == {"succeeded": 1, "failed": 1}


def test_cache_and_snapshot_rollback_together_on_midtransaction_failure(
    settings, fixture_source
):
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    with store.connect() as connection, connection:
        connection.executescript("""
            CREATE TRIGGER injected_failure
            BEFORE INSERT ON report_snapshots
            BEGIN
                SELECT RAISE(ABORT, 'injected');
            END;
        """)
    with pytest.raises(sqlite3.IntegrityError):
        generate_report(settings, REPORT_DAY, source=fixture_source)
    assert store.snapshot(REPORT_DAY) is None
    assert store.observations(REPORT_DAY - timedelta(days=42), REPORT_DAY) == {}
    assert store.subscriptions(REPORT_DAY - timedelta(days=42), REPORT_DAY) == {}
    assert store.summary()["processed_days"] == 0


def test_incomplete_adapter_result_is_failure_not_filled_in_as_zero(
    settings, fixture_source
):
    fixture_source.transform = lambda items: items[:-1]
    with pytest.raises(ValueError, match="incomplete coverage"):
        generate_report(settings, REPORT_DAY, source=fixture_source)
    assert Store(settings.db_path).snapshot(REPORT_DAY) is None


def test_refresh_requeries_all_context_and_replaces_days(settings, fixture_source):
    generate_report(settings, REPORT_DAY, source=fixture_source)
    generate_report(settings, REPORT_DAY, refresh=True, source=fixture_source)
    assert len(fixture_source.calls) == 2
    assert all(window.days == 42 for window in fixture_source.calls)
    assert Store(settings.db_path).summary()["processed_days"] == 1


def test_missing_ranges_group_adjacent_days():
    start = date(2026, 6, 1)
    cached = {(source, start + timedelta(days=1)): None for source in SOURCES}
    windows = missing_ranges(start, start + timedelta(days=3), cached)
    assert len(windows) == 2
    assert [window.days for window in windows] == [1, 1]


def test_markdown_export_is_utf8_and_replaces_existing_file(tmp_path):
    path = tmp_path / "reports" / "report.md"
    write_report(path, "ПРАЙМ")
    write_report(path, "Новый отчёт")
    assert path.read_text(encoding="utf-8") == "Новый отчёт"
    assert list(path.parent.glob("*.tmp")) == []
