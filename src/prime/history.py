"""Prepare bounded source aggregates for offline analysis and calibration."""

import logging
from collections import Counter
from datetime import date, timedelta

from prime.anomalies import (
    INCIDENT_LOOKBACK,
    daily_inputs,
    evaluate_day,
    incident_transitions,
)
from prime.config import Settings
from prime.models import SOURCES
from prime.pipeline import CacheMiss, missing_ranges
from prime.sources.postgres import PostgresSource
from prime.storage import Store

logger = logging.getLogger(__name__)


def prepare_history(
    settings: Settings,
    start: date,
    end: date,
    *,
    chunk_days: int = 28,
    source=None,
) -> dict:
    """Load inclusive EVENT dates without calculating reports or fetching FX."""
    if not settings.history_start <= start <= end <= settings.history_end:
        raise ValueError("Preparation dates must be inside source history")

    if not 1 <= chunk_days <= 31:
        raise ValueError("chunk_days must be between 1 and 31")

    store = Store(settings.db_path)
    store.initialize(settings.replay_start)

    before = store.summary()
    end_exclusive = end + timedelta(days=1)
    cursor = start
    fetched_days = 0
    fetched_windows = 0
    reader = source

    logger.info(
        "History preparation started start=%s end_inclusive=%s chunk_days=%s",
        start,
        end,
        chunk_days,
    )

    while cursor < end_exclusive:
        chunk_end = min(
            cursor + timedelta(days=chunk_days),
            end_exclusive,
        )

        observations = store.observations(cursor, chunk_end)
        subscriptions = store.subscriptions(cursor, chunk_end)

        coverage = {
            **observations,
            **{("subscriptions", day): item for day, item in subscriptions.items()},
        }

        windows = missing_ranges(
            cursor,
            chunk_end,
            coverage,
            sources=(*SOURCES, "subscriptions"),
        )

        if not windows:
            logger.info(
                "History interval already cached start=%s end_exclusive=%s",
                cursor,
                chunk_end,
            )

        for window in windows:
            if reader is None:
                reader = PostgresSource(settings)

            new_observations = reader.fetch(window)
            new_subscriptions = reader.fetch_subscriptions(window)

            expected_days = {
                window.start.date() + timedelta(days=offset)
                for offset in range(window.days)
            }

            if {item.day for item in new_observations} != expected_days or {
                item.day for item in new_subscriptions
            } != expected_days:
                raise ValueError("Source returned unexpected preparation dates")

            store.cache_sources(
                new_observations,
                new_subscriptions,
            )

            fetched_days += window.days
            fetched_windows += 1

            logger.info(
                "History interval saved start=%s end_exclusive=%s days=%s",
                window.start.date(),
                window.end.date(),
                window.days,
            )

        cursor = chunk_end

    after = store.summary()
    total_days = (end_exclusive - start).days

    logger.info(
        "History preparation completed calendar_days=%s fetched_days=%s",
        total_days,
        fetched_days,
    )

    return {
        "event_start": start.isoformat(),
        "event_end_inclusive": end.isoformat(),
        "calendar_days": total_days,
        "fetched_days": fetched_days,
        "already_cached_days": total_days - fetched_days,
        "fetched_windows": fetched_windows,
        "source_observations_written": fetched_days * len(SOURCES),
        "subscription_days_written": fetched_days,
        "coverage_complete": True,
        "quality_checked": False,
        "processed_reports_before": before["processed_days"],
        "processed_reports_after": after["processed_days"],
        "replay_before": before["next_report_date"],
        "replay_after": after["next_report_date"],
    }


def audit_alerts(settings: Settings, start: date, end: date) -> dict:
    """Evaluate cached event dates without writing reports or touching the network."""
    if not settings.history_start <= start <= end <= settings.history_end:
        raise ValueError("Audit dates must be inside source history")
    store = Store(settings.db_path)
    if not store.path.is_file():
        raise CacheMiss("No local source cache for alert audit")
    context = max(settings.history_start, start - timedelta(days=42))
    stop = end + timedelta(days=1)
    observations = store.observations(context, stop)
    subscriptions = store.subscriptions(context, stop)
    coverage = {
        **observations,
        **{("subscriptions", day): item for day, item in subscriptions.items()},
    }
    if missing_ranges(context, stop, coverage, sources=(*SOURCES, "subscriptions")):
        raise CacheMiss("Incomplete local source cache for alert audit")
    inputs = daily_inputs(context, stop, observations, subscriptions, settings)
    assessments = {
        day: evaluate_day(day, inputs, settings)
        for day in inputs
        if day >= start - timedelta(days=INCIDENT_LOOKBACK)
    }
    counts: dict[str, Counter] = {}
    events = []
    for day in assessments:
        if day < start:
            continue
        for rule, finding in incident_transitions(day, assessments).items():
            state = finding["state"]
            counts.setdefault(rule, Counter())[state] += 1
            if state in {"opened", "ongoing", "resolved"}:
                events.append({"event_day": day.isoformat(), "rule": rule, **finding})
    return {
        "event_start": start.isoformat(),
        "event_end_inclusive": end.isoformat(),
        "counts": {rule: dict(count) for rule, count in counts.items()},
        "events": events,
    }
