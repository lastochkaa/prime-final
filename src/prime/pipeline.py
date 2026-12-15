"""Historical metrics, quality and factor analysis with explicit offline coverage."""

import logging
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from prime.anomalies import (
    INCIDENT_LOOKBACK,
    daily_inputs,
    evaluate_day,
    incident_transitions,
)
from prime.config import Settings
from prime.factors import revenue_factors
from prime.fx import attach_fx
from prime.locking import calculation_lock
from prime.metrics import payment_metrics, subscription_metrics
from prime.models import SOURCES, Observation, SubscriptionDay
from prime.periods import DateWindow, report_periods
from prime.quality import check_day, check_subscription_day
from prime.reports import export_report, render_report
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
    sources=SOURCES,
) -> list[DateWindow]:
    """Coalesce missing calendar days to avoid per-row/per-day network requests."""
    missing = []
    day = start
    while day < end:
        if any((source, day) not in cached for source in sources):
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
    fx_fetcher=None,
) -> dict:
    with calculation_lock(settings.db_path):
        store = Store(settings.db_path)
        store.initialize(settings.replay_start)
        store.recover_interrupted_runs()
        return _generate_report(
            settings,
            report_date,
            offline=offline,
            refresh=refresh,
            source=source,
            fx_fetcher=fx_fetcher,
        )


def _generate_report(
    settings: Settings,
    report_date: date,
    *,
    offline: bool = False,
    refresh: bool = False,
    source=None,
    fx_fetcher=None,
    mode: str = "report",
    delivery_namespace: str | None = None,
    export_path: Path | None = None,
) -> dict:
    """Internal calculation; caller must own calculation_lock."""
    if offline and refresh:
        raise ValueError("Offline and refresh cannot be combined")
    periods = report_periods(report_date, settings.history_start, settings.history_end)
    # 14 reported days + four historical same-weekday samples for the oldest day.
    context_start = max(settings.history_start, report_date - timedelta(days=42))
    store = Store(settings.db_path)
    store.initialize(settings.replay_start)
    pending = store.pending_replay_delivery()
    if pending and pending["report_date"] == report_date.isoformat():
        raise ValueError("Finish pending replay delivery before replacing its snapshot")
    run_id = store.start_run(report_date, mode)
    logger.info(
        "Report started run_id=%s report_date=%s offline=%s refresh=%s",
        run_id,
        report_date,
        offline,
        refresh,
    )
    try:
        observations = store.observations(context_start, report_date)
        subscriptions = store.subscriptions(context_start, report_date)
        ranges = (
            [date_window(context_start, report_date)]
            if refresh
            else missing_ranges(context_start, report_date, observations)
        )
        subscription_ranges = (
            [date_window(context_start, report_date)]
            if refresh
            else missing_ranges(
                context_start,
                report_date,
                {("subscriptions", day): item for day, item in subscriptions.items()},
                sources=("subscriptions",),
            )
        )
        if offline and (ranges or subscription_ranges):
            raise CacheMiss(
                "Offline cache does not cover all required sources and history"
            )

        fetched: list[Observation] = []
        fetched_subscriptions: list[SubscriptionDay] = []
        if ranges or subscription_ranges:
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
            for window in subscription_ranges:
                batch = reader.fetch_subscriptions(window)
                expected = {
                    window.start.date() + timedelta(days=offset)
                    for offset in range(window.days)
                }
                if (
                    len(batch) != window.days
                    or {item.day for item in batch} != expected
                ):
                    raise ValueError("Incomplete subscription source coverage")
                fetched_subscriptions.extend(batch)
            subscriptions.update((item.day, item) for item in fetched_subscriptions)

        checks = []
        first_checked = max(settings.history_start, periods.previous_week.start.date())
        day = first_checked
        while day < report_date:
            checks.extend(check_day(day, observations, settings))
            checks.extend(check_subscription_day(day, subscriptions, observations))
            day += timedelta(days=1)
        metrics = {
            name: payment_metrics(getattr(periods, name), observations, checks)
            for name in ("day", "week", "previous_week")
        }
        for name, result in metrics.items():
            subscription_result = subscription_metrics(
                getattr(periods, name), subscriptions, checks
            )
            result["metrics"].update(subscription_result["metrics"])
            result["subscription_quality"] = {
                key: subscription_result[key]
                for key in ("reliable", "cached_days", "usable_days")
            }
            result["subscription_channels"] = subscription_result["channels"]
        degraded = any(item.status != "ok" for item in checks) or any(
            not item["reliable"] or not item["subscription_quality"]["reliable"]
            for item in metrics.values()
        )
        fx = attach_fx(
            metrics,
            observations,
            currency=settings.fx_currency,
            db_path=settings.db_path,
            offline=offline,
            refresh=refresh,
            fetcher=fx_fetcher,
        )

        if fx["status"] in {"partial", "unavailable"}:
            degraded = True
        evidence = []
        day = periods.previous_week.start.date()
        while day < report_date:
            row = {"day": day.isoformat()}
            for source_name in SOURCES:
                item = observations.get((source_name, day))
                row[source_name] = item.event_count if item else None
            evidence.append(row)
            day += timedelta(days=1)

        inputs = daily_inputs(
            context_start, report_date, observations, subscriptions, settings
        )
        event_day = report_date - timedelta(days=1)
        assessments = {
            day: evaluate_day(day, inputs, settings)
            for day in inputs
            if day >= event_day - timedelta(days=INCIDENT_LOOKBACK)
        }
        alerts = incident_transitions(event_day, assessments)

        payload = {
            "schema_version": 4,
            "report_date": report_date.isoformat(),
            "timezone": "UTC",
            "status": "degraded" if degraded else "succeeded",
            "data_mode": "offline"
            if offline
            else ("postgres" if fetched or fetched_subscriptions else "cache"),
            "context_start": context_start.isoformat(),
            "periods": metrics,
            "fx": fx,
            "daily_evidence": evidence,
            "quality": [item.to_dict() for item in checks],
            "alerts": alerts,
            "factors": revenue_factors(metrics["previous_week"], metrics["week"]),
            "source_retrieved_at": sorted(
                {
                    item.retrieved_at.astimezone(UTC).isoformat()
                    for item in [*observations.values(), *subscriptions.values()]
                }
            ),
        }
        # Render before committing, so a rendering exception cannot mark success.
        payload["markdown"] = render_report(payload)
        if export_path is not None:
            export_report(payload, export_path)
        store.complete_run(
            run_id,
            payload,
            degraded=degraded,
            observations=fetched,
            subscriptions=fetched_subscriptions,
            delivery_namespace=delivery_namespace,
        )
        for rule, alert in alerts.items():
            if alert["state"] in {"opened", "ongoing", "resolved"}:
                logger.info(
                    "Alert report_date=%s event_day=%s rule=%s state=%s",
                    report_date,
                    event_day,
                    rule,
                    alert["state"],
                )
        logger.info(
            "Report completed run_id=%s report_date=%s status=%s "
            "fetched_observations=%s subscription_days=%s findings=%s",
            run_id,
            report_date,
            payload["status"],
            len(fetched),
            len(fetched_subscriptions),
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
