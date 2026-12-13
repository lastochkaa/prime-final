"""Conservative data-quality checks; not business anomaly detection."""

from dataclasses import asdict, dataclass
from datetime import UTC, date, timedelta
from statistics import median

from prime.config import Settings
from prime.models import Observation


@dataclass(frozen=True)
class QualityCheck:
    day: str
    code: str
    status: str
    blocks_metrics: bool
    detail: str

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
