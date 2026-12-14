"""Conservative data-quality checks; not business anomaly detection."""

from dataclasses import asdict, dataclass
from datetime import UTC, date, timedelta
from statistics import median

from prime.config import Settings
from prime.models import Observation, SubscriptionDay


@dataclass(frozen=True)
class QualityCheck:
    day: str
    code: str
    status: str
    blocks_metrics: bool
    detail: str
    metric_scope: str = "payments"

    def to_dict(self) -> dict:
        return asdict(self)


def check_day(
    day: date,
    observations: dict[tuple[str, date], Observation],
    settings: Settings,
) -> list[QualityCheck]:
    checks = []

    def add(code, status, blocks, detail):
        checks.append(QualityCheck(day.isoformat(), code, status, blocks, detail))

    payment = observations.get(("payments", day))
    present = payment is not None and payment.event_count > 0
    add(
        "payments_present",
        "ok" if present else "error",
        not present,
        "Payment events observed"
        if present
        else "No payment events observed; a valid zero revenue is NOT established",
    )
    missing = [
        source
        for source in ("transactions", "service_usage")
        if (item := observations.get((source, day))) is None or item.event_count == 0
    ]
    add(
        "related_sources_present",
        "error" if missing else "ok",
        bool(missing),
        "No events in related sources: " + ", ".join(missing)
        if missing
        else "Transactions and service sessions observed",
    )
    if not present:
        return checks

    invalid_amounts = payment.fields["invalid_amounts"]
    add(
        "payment_amounts_valid",
        "error" if invalid_amounts else "ok",
        bool(invalid_amounts),
        f"Nonpositive or null amounts: {invalid_amounts}",
    )
    invalid_statuses = payment.fields["invalid_statuses"]
    add(
        "payment_statuses_valid",
        "error" if invalid_statuses else "ok",
        bool(invalid_statuses),
        f"Unknown or null statuses: {invalid_statuses}",
    )
    categorized = sum(
        payment.fields[name] for name in ("successful", "failed", "refunded")
    )
    consistent = categorized == payment.event_count
    add(
        "payment_count_consistency",
        "ok" if consistent else "error",
        not consistent,
        f"Attempts: {payment.event_count}; known status counts: {categorized}",
    )
    temporal_gap = (
        payment.event_count >= settings.coverage_min_events
        and payment.last_event.astimezone(UTC).hour < settings.expected_last_hour
    )
    add(
        "payment_time_coverage",
        "error" if temporal_gap else "ok",
        temporal_gap,
        f"Last event (UTC): {payment.last_event.astimezone(UTC).isoformat()}; "
        f"minimum expected hour for >= {settings.coverage_min_events} events: "
        f"{settings.expected_last_hour}",
    )

    baseline = []
    for week in range(1, 5):
        previous = observations.get(("payments", day - timedelta(weeks=week)))
        if previous is not None and previous.event_count > 0:
            temporal_ok = (
                previous.event_count < settings.coverage_min_events
                or previous.last_event.astimezone(UTC).hour
                >= settings.expected_last_hour
            )
            related_ok = all(
                (related := observations.get((source, previous.day))) is not None
                and related.event_count > 0
                for source in ("transactions", "service_usage")
            )
            if (
                temporal_ok
                and related_ok
                and not previous.fields["invalid_amounts"]
                and not previous.fields["invalid_statuses"]
            ):
                baseline.append(previous.event_count)

    if len(baseline) < settings.volume_min_samples:
        add(
            "payment_volume",
            "insufficient_history",
            False,
            f"Usable previous same-weekday samples: {len(baseline)}",
        )
    else:
        expected = median(baseline)
        low = payment.event_count < expected * settings.volume_min_ratio
        add(
            "payment_volume",
            "warning" if low else "ok",
            False,
            f"Attempts: {payment.event_count}; historical median: {expected}; "
            f"minimum ratio: {settings.volume_min_ratio}. "
            "Low volume alone does not prove a broken export.",
        )
    return checks


def check_subscription_day(
    day: date,
    subscriptions: dict[date, SubscriptionDay],
    observations: dict,
) -> list[QualityCheck]:
    item = subscriptions.get(day)
    checks = []

    def add(code, status, blocks, detail):
        checks.append(
            QualityCheck(day.isoformat(), code, status, blocks, detail, "subscriptions")
        )

    if item is None:
        add("subscriptions_cached", "error", True, "Subscription aggregate not cached")
        return checks
    add("subscriptions_cached", "ok", False, "Source aggregate is cached")
    invalid = item.total("invalid_intervals")
    add(
        "subscription_intervals",
        "error" if invalid else "ok",
        bool(invalid),
        f"Observed cancellation-before-start references: {invalid}",
    )
    flow_valid = all(
        min(
            channel.active_start,
            channel.active_end,
            channel.new_subscriptions,
            channel.cancelled_subscriptions,
        )
        >= 0
        and channel.active_end
        == channel.active_start
        + channel.new_subscriptions
        - channel.cancelled_subscriptions
        for channel in item.channels
    )
    add(
        "subscription_flow",
        "ok" if flow_valid else "error",
        not flow_valid,
        "Active end must equal active start + new - cancelled, with nonnegative counts",
    )
    previous = subscriptions.get(day - timedelta(days=1))
    previous_channels = (
        {entry.channel: entry.active_end for entry in previous.channels}
        if previous is not None
        else {}
    )
    current_channels = {entry.channel: entry.active_start for entry in item.channels}
    continuous = previous is None or all(
        previous_channels.get(name, 0) == current_channels.get(name, 0)
        for name in previous_channels.keys() | current_channels.keys()
    )
    add(
        "subscription_continuity",
        "ok" if continuous else "error",
        not continuous,
        "Each channel's opening active count must match its preceding closing count",
    )
    payment = observations.get(("payments", day))
    suspicious_empty = (
        item.total("active_start") == 0
        and item.total("active_end") == 0
        and item.total("new_subscriptions") == 0
        and item.total("cancelled_subscriptions") == 0
        and payment is not None
        and payment.event_count > 0
    )
    add(
        "subscription_source_plausibility",
        "error" if suspicious_empty else "ok",
        suspicious_empty,
        "An entirely empty subscription population alongside payments is suspicious"
        if suspicious_empty
        else "Subscription population is consistent with the presence of events",
    )
    related_missing = any(
        (related := observations.get((source, day))) is None or related.event_count == 0
        for source in ("transactions", "service_usage")
    )
    ambiguous_event_gap = (
        item.total("active_start") > 0
        and item.total("new_subscriptions") == 0
        and item.total("cancelled_subscriptions") == 0
        and related_missing
    )
    add(
        "subscription_event_coverage",
        "error" if ambiguous_event_gap else "ok",
        ambiguous_event_gap,
        "No subscription starts or cancellations alongside missing related streams; "
        "closing state may be stale, so zero changes are not confirmed"
        if ambiguous_event_gap
        else "No combined evidence of missing subscription lifecycle events",
    )
    missing = item.total("missing_owners")
    add(
        "subscription_owner_links",
        "warning" if missing else "ok",
        False,
        f"Unmatched owner references (not distinct customers): {missing}; "
        "unknown_owner is retained rather than dropped",
    )
    return checks
