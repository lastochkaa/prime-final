"""Payment-report pipeline with bounded fetching and explicit offline coverage."""

import logging
from datetime import UTC, date, datetime, time, timedelta

from prime.config import Settings
from prime.metrics import payment_metrics
from prime.models import SOURCES, Observation
from prime.periods import DateWindow, report_periods
from prime.quality import check_day
from prime.reports import render_report
from prime.sources.postgres import PostgresSource
from prime.storage import Store

logger = logging.getLogger(__name__)


class CacheMiss(RuntimeError):
    """An offline report cannot invent observations for uncached dates."""


def date_window(start: date, end: date) -> DateWindow:
    return DateWindow(
        datetime.combine(start, time.min, tzinfo=UTC),
        datetime.combine(end, time.min, tzinfo=UTC),
    )


def missing_ranges(
    start: date,
    end: date,
    cached: dict,
) -> list[DateWindow]:
    """Coalesce missing calendar days to avoid per-row/per-day network requests."""
    missing = []
    day = start
    while day < end:
        if any((source, day) not in cached for source in SOURCES):
            missing.append(day)
        day += timedelta(days=1)
    ranges = []
    for day in missing:
        if ranges and ranges[-1].end.date() == day:
            ranges[-1] = date_window(ranges[-1].start.date(), day + timedelta(days=1))
        else:
            ranges.append(date_window(day, day + timedelta(days=1)))
    return ranges


def generate_report(
    settings: Settings,
    report_date: date,
    *,
    offline: bool = False,
    refresh: bool = False,
    source=None,
) -> dict:
    if offline and refresh:
        raise ValueError("Offline and refresh cannot be combined")
    periods = report_periods(report_date, settings.history_start, settings.history_end)
    # 14 reported days + four historical same-weekday samples for the oldest day.
    context_start = max(settings.history_start, report_date - timedelta(days=42))
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    run_id = store.start_run(report_date, "report")
    logger.info(
        "Report started run_id=%s report_date=%s offline=%s refresh=%s",
        run_id,
        report_date,
        offline,
        refresh,
    )
    try:
        observations = store.observations(context_start, report_date)
        ranges = (
            [date_window(context_start, report_date)]
            if refresh
            else missing_ranges(context_start, report_date, observations)
        )
        if offline and ranges:
            raise CacheMiss(
                "Offline cache does not cover all required sources and history"
            )

        fetched: list[Observation] = []
        if ranges:
            reader = source if source is not None else PostgresSource(settings)
            for window in ranges:
                batch = reader.fetch(window)
                keys = {(item.source, item.day) for item in batch}
                if (
                    len(keys) != len(batch)
                    or len(keys) != len(SOURCES) * window.days
                    or missing_ranges(
                        window.start.date(),
                        window.end.date(),
                        {(item.source, item.day): item for item in batch},
                    )
                ):
                    raise ValueError("Source adapter returned incomplete coverage")
                fetched.extend(batch)
            observations.update(((item.source, item.day), item) for item in fetched)

        checks = []
        first_checked = max(settings.history_start, periods.previous_week.start.date())
        day = first_checked
        while day < report_date:
            checks.extend(check_day(day, observations, settings))
            day += timedelta(days=1)
        metrics = {
            name: payment_metrics(getattr(periods, name), observations, checks)
            for name in ("day", "week", "previous_week")
        }
        degraded = any(item.status != "ok" for item in checks) or any(
            not item["reliable"] for item in metrics.values()
        )
        evidence = []
        day = periods.previous_week.start.date()
        while day < report_date:
            row = {"day": day.isoformat()}
            for source_name in SOURCES:
                item = observations.get((source_name, day))
                row[source_name] = item.event_count if item else None
            evidence.append(row)
            day += timedelta(days=1)

        payload = {
            "report_date": report_date.isoformat(),
            "timezone": "UTC",
            "status": "degraded" if degraded else "succeeded",
            "data_mode": "offline" if offline else ("postgres" if fetched else "cache"),
            "context_start": context_start.isoformat(),
            "periods": metrics,
            "daily_evidence": evidence,
            "quality": [item.to_dict() for item in checks],
            "source_retrieved_at": sorted(
                {
                    item.retrieved_at.astimezone(UTC).isoformat()
                    for item in observations.values()
                }
            ),
        }
        # Render before committing, so a rendering exception cannot mark success.
        payload["markdown"] = render_report(payload)
        store.complete_run(run_id, payload, degraded=degraded, observations=fetched)
        logger.info(
            "Report completed run_id=%s report_date=%s status=%s "
            "fetched_observations=%s findings=%s",
            run_id,
            report_date,
            payload["status"],
            len(fetched),
            sum(item.status != "ok" for item in checks),
        )
        return payload
    except Exception as exc:
        store.fail_run(run_id, exc)
        logger.exception(
            "Report failed run_id=%s report_date=%s error_type=%s",
            run_id,
            report_date,
            type(exc).__name__,
        )
        raise
