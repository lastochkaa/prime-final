from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.dialects import postgresql

from prime.models import SubscriptionChannelDay, SubscriptionDay
from prime.pipeline import CacheMiss, date_window, generate_report
from prime.quality import check_subscription_day
from prime.sources.subscriptions import (
    reconstruct_subscription_days,
    subscription_statements,
)
from prime.storage import Store

REPORT_DAY = date(2026, 6, 10)
EVENT_DAY = REPORT_DAY - timedelta(days=1)
RETRIEVED = datetime(2026, 12, 1, tzinfo=UTC)


def test_subscription_opening_query_is_asof_not_ended_at_is_null():
    opening, events = subscription_statements("prime")
    sql = str(opening.compile(dialect=postgresql.dialect()))
    assert "subscriptions.started_at < %(start)s" in sql
    assert "subscriptions.ended_at >= %(start)s" in sql
    assert "subscriptions.ended_at IS NULL" in sql
    assert "LEFT OUTER JOIN prime.clients" in sql
    event_sql = str(events.compile(dialect=postgresql.dialect()))
    assert "subscriptions.ended_at < %(end)s" in event_sql
    assert "subscriptions.started_at < %(end)s" in event_sql
    assert "without_channel" in opening.compile().params.values()
    for query in (sql, event_sql):
        assert "subscription_members" not in query
        assert "tariffs" not in query
        assert "payments" not in query


def test_real_query_treats_future_cancellation_like_no_cancellation():
    # Execute the portable opening-count query on an isolated SQLite source.
    # This tests the predicate itself, not just a mocked expected result.
    opening, _ = subscription_statements(None)
    metadata = opening.get_final_froms()[0].left.metadata
    subscriptions, clients = (
        metadata.tables["subscriptions"],
        metadata.tables["clients"],
    )
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    owner = uuid4()
    cutoff = datetime(2026, 6, 10, tzinfo=UTC)
    try:
        with engine.begin() as connection:
            connection.execute(
                clients.insert(), {"client_id": owner, "acquisition_channel": None}
            )
            connection.execute(
                subscriptions.insert(),
                [
                    {
                        "owner_client_id": owner,
                        "started_at": datetime(2026, 1, 1, tzinfo=UTC),
                        "ended_at": datetime(2026, 8, 22, tzinfo=UTC),
                    },
                    {
                        # Ending exactly on the boundary is still active BEFORE it.
                        "owner_client_id": owner,
                        "started_at": datetime(2026, 1, 1, tzinfo=UTC),
                        "ended_at": cutoff,
                    },
                    {
                        # Starting exactly on the boundary belongs to the next day.
                        "owner_client_id": owner,
                        "started_at": cutoff,
                        "ended_at": None,
                    },
                ],
            )
            before = connection.execute(opening, {"start": cutoff}).mappings().one()
            assert before["active_start"] == 2
            assert before["channel"] == "without_channel"
            connection.execute(
                update(subscriptions)
                .where(subscriptions.c.ended_at > cutoff)
                .values(ended_at=None)
            )
            after = connection.execute(opening, {"start": cutoff}).mappings().one()
            assert dict(before) == dict(after)
    finally:
        engine.dispose()


def test_opening_stock_is_carried_through_days_without_events():
    window = date_window(date(2026, 6, 8), REPORT_DAY)
    days = reconstruct_subscription_days(
        [{"channel": "organic", "active_start": 100, "missing_owners": 0}],
        [
            {
                "day": date(2026, 6, 8),
                "channel": "organic",
                "new_subscriptions": 2,
                "cancelled_subscriptions": 3,
            }
        ],
        window,
        RETRIEVED,
    )
    assert days[0].total("active_end") == 99
    assert days[1].total("active_start") == 99
    assert days[1].total("active_end") == 99
    assert days[1].total("new_subscriptions") == 0
    assert days[1].total("cancelled_subscriptions") == 0
    assert SubscriptionDay.from_dict(days[1].to_dict()) == days[1]


def test_events_at_report_cutoff_are_not_silently_accepted():
    window = date_window(EVENT_DAY, REPORT_DAY)
    with pytest.raises(ValueError, match="Unexpected"):
        reconstruct_subscription_days(
            [], [{"day": REPORT_DAY, "channel": "organic"}], window, RETRIEVED
        )


def test_weekly_active_is_last_snapshot_not_sum(settings, fixture_source):
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day, week = report["periods"]["day"], report["periods"]["week"]
    assert (
        week["metrics"]["active_subscriptions"]
        == day["metrics"]["active_subscriptions"]
    )
    assert week["metrics"]["new_subscriptions"] == 14
    assert week["metrics"]["cancelled_subscriptions"] == 7
    assert week["subscription_quality"]["usable_days"] == 7
    for field in (
        "active_subscriptions",
        "new_subscriptions",
        "cancelled_subscriptions",
    ):
        assert (
            sum(item[field] for item in week["subscription_channels"])
            == week["metrics"][field]
        )


def test_subscription_failure_blocks_only_subscription_metrics(
    settings, fixture_source
):
    fixture_source.subscription_transform = lambda items: [
        replace(
            item,
            channels=(replace(item.channels[0], active_end=-1),),
        )
        if item.day == EVENT_DAY
        else item
        for item in items
    ]
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = report["periods"]["day"]
    assert day["metrics"]["active_subscriptions"] is None
    assert day["metrics"]["revenue_kopecks"] == 2700000
    assert report["factors"]["available"]
    assert report["status"] == "degraded"


def test_missing_payments_do_not_invalidate_independent_subscription_stock(
    settings, fixture_source
):
    from prime.models import PAYMENT_FIELDS

    fixture_source.transform = lambda items: [
        replace(
            item,
            event_count=0,
            first_event=None,
            last_event=None,
            fields=dict.fromkeys(PAYMENT_FIELDS, 0),
        )
        if item.source == "payments" and item.day == EVENT_DAY
        else item
        for item in items
    ]
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = report["periods"]["day"]
    assert not day["reliable"]
    assert day["subscription_quality"]["reliable"]
    assert day["metrics"]["active_subscriptions"] is not None
    assert not report["factors"]["available"]


def test_without_channel_is_preserved_in_counts_and_report(settings, fixture_source):
    def split(items):
        return [
            replace(
                item,
                channels=(
                    replace(
                        item.channels[0],
                        active_start=item.channels[0].active_start - 100,
                        active_end=item.channels[0].active_end - 100,
                    ),
                    SubscriptionChannelDay("without_channel", 100, 100, 0, 0),
                ),
            )
            for item in items
        ]

    fixture_source.subscription_transform = split
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert "| without_channel | 100 |" in report["markdown"]
    metrics = report["periods"]["week"]
    assert (
        sum(item["active_subscriptions"] for item in metrics["subscription_channels"])
        == metrics["metrics"]["active_subscriptions"]
    )


def test_mass_cancellations_are_visible_in_channel_without_fake_alerts(
    settings, fixture_source
):
    def split(items):
        result = []
        for item in items:
            original = item.channels[0]
            cancelled = 14000 if item.day == EVENT_DAY else 0
            partner_start = 6000 if item.day > EVENT_DAY else 20000
            result.append(
                replace(
                    item,
                    channels=(
                        replace(
                            original,
                            active_start=original.active_start - 20000,
                            active_end=original.active_end - 20000,
                        ),
                        SubscriptionChannelDay(
                            "partner_telecom",
                            partner_start,
                            partner_start - cancelled,
                            0,
                            cancelled,
                        ),
                    ),
                )
            )
        return result

    fixture_source.subscription_transform = split
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = report["periods"]["day"]
    partner = next(
        row
        for row in day["subscription_channels"]
        if row["channel"] == "partner_telecom"
    )
    assert partner["cancelled_subscriptions"] == 14000
    assert day["metrics"]["cancelled_subscriptions"] == 14001
    assert day["subscription_quality"]["reliable"]
    assert report["status"] == "succeeded"  # Counts aren't yet business-anomaly rules.


def test_subscription_cache_repeats_and_fetches_only_one_new_day(
    settings, fixture_source
):
    first = generate_report(settings, REPORT_DAY, source=fixture_source)
    repeated = generate_report(
        settings, REPORT_DAY, offline=True, source=fixture_source
    )
    assert first["periods"] == repeated["periods"]
    assert first["factors"] == repeated["factors"]
    assert len(fixture_source.subscription_calls) == 1
    generate_report(settings, REPORT_DAY + timedelta(days=1), source=fixture_source)
    assert fixture_source.subscription_calls[-1].days == 1


def test_old_payment_only_cache_cannot_fabricate_offline_subscription_metrics(
    settings, fixture_source
):
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    run = store.start_run(REPORT_DAY, "report")
    store.complete_run(
        run,
        {"old_version": True},
        observations=fixture_source.fetch(
            date_window(REPORT_DAY - timedelta(days=42), REPORT_DAY)
        ),
    )
    with pytest.raises(CacheMiss):
        generate_report(settings, REPORT_DAY, offline=True)
    assert store.subscriptions(REPORT_DAY - timedelta(days=42), REPORT_DAY) == {}
    # A normal run adds only the missing subscription aggregates.
    old_calls = len(fixture_source.calls)
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    assert len(fixture_source.calls) == old_calls
    assert report["periods"]["day"]["subscription_quality"]["reliable"]


def test_duplicate_subscription_channels_are_rejected():
    row = SubscriptionChannelDay("organic", 1, 1, 0, 0)
    with pytest.raises(ValueError, match="Duplicate"):
        SubscriptionDay(EVENT_DAY, (row, row), RETRIEVED)


def test_channel_discontinuity_is_not_hidden_by_matching_global_totals():
    previous = SubscriptionDay(
        EVENT_DAY - timedelta(days=1),
        (
            SubscriptionChannelDay("organic", 10, 10, 0, 0),
            SubscriptionChannelDay("without_channel", 5, 5, 0, 0),
        ),
        RETRIEVED,
    )
    current = SubscriptionDay(
        EVENT_DAY,
        (
            SubscriptionChannelDay("organic", 9, 9, 0, 0),
            SubscriptionChannelDay("without_channel", 6, 6, 0, 0),
        ),
        RETRIEVED,
    )
    assert previous.total("active_end") == current.total("active_start")
    checks = check_subscription_day(
        EVENT_DAY, {previous.day: previous, current.day: current}, {}
    )
    continuity = next(item for item in checks if item.code == "subscription_continuity")
    assert continuity.status == "error"
    assert continuity.blocks_metrics
    assert continuity.metric_scope == "subscriptions"


def test_unknown_owner_is_a_warning_not_a_disappearing_subscription():
    current = SubscriptionDay(
        EVENT_DAY,
        (SubscriptionChannelDay("unknown_owner", 10, 10, 0, 0, missing_owners=10),),
        RETRIEVED,
    )
    checks = check_subscription_day(EVENT_DAY, {EVENT_DAY: current}, {})
    owner = next(item for item in checks if item.code == "subscription_owner_links")
    assert owner.status == "warning"
    assert not owner.blocks_metrics
    assert current.total("active_end") == 10


def test_invalid_subscription_interval_blocks_only_its_metric_scope(
    settings, fixture_source
):
    fixture_source.subscription_transform = lambda items: [
        replace(
            item,
            channels=(replace(item.channels[0], invalid_intervals=1),),
        )
        if item.day == EVENT_DAY
        else item
        for item in items
    ]
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = report["periods"]["day"]
    assert day["metrics"]["active_subscriptions"] is None
    assert day["metrics"]["revenue_kopecks"] == 2700000
    assert report["factors"]["available"]


@pytest.mark.parametrize("related_missing", [True, False])
def test_zero_subscription_events_need_context_not_automatic_zero_or_error(
    settings, fixture_source, related_missing
):
    fixture_source.subscription_transform = lambda items: [
        replace(
            item,
            channels=(
                replace(
                    item.channels[0],
                    new_subscriptions=0,
                    cancelled_subscriptions=0,
                    active_end=item.channels[0].active_start,
                ),
            ),
        )
        if item.day == EVENT_DAY
        else item
        for item in items
    ]
    if related_missing:
        fixture_source.transform = lambda items: [
            replace(item, event_count=0, first_event=None, last_event=None)
            if item.day == EVENT_DAY
            and item.source in ("transactions", "service_usage")
            else item
            for item in items
        ]
    report = generate_report(settings, REPORT_DAY, source=fixture_source)
    day = report["periods"]["day"]
    assert day["subscription_quality"]["reliable"] is not related_missing
    assert day["metrics"]["new_subscriptions"] == (None if related_missing else 0)
    assert day["metrics"]["cancelled_subscriptions"] == (None if related_missing else 0)


def test_incomplete_subscription_batch_does_not_save_partial_payment_cache(
    settings, fixture_source
):
    fixture_source.subscription_transform = lambda items: items[:-1]
    with pytest.raises(ValueError, match="Incomplete subscription"):
        generate_report(settings, REPORT_DAY, source=fixture_source)
    store = Store(settings.db_path)
    start = REPORT_DAY - timedelta(days=42)
    assert store.subscriptions(start, REPORT_DAY) == {}
    assert store.observations(start, REPORT_DAY) == {}
    assert store.snapshot(REPORT_DAY) is None
