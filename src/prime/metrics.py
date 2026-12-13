"""Payment metrics use integer kopecks and weighted period denominators."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from prime.models import Observation
from prime.periods import DateWindow
from prime.quality import QualityCheck


def payment_metrics(
    window: DateWindow,
    observations: dict,
    checks: list[QualityCheck],
) -> dict:
    days = [
        window.start.date() + timedelta(days=offset) for offset in range(window.days)
    ]
    blocked = {item.day for item in checks if item.blocks_metrics}
    payments: list[Observation] = [
        item
        for day in days
        if (item := observations.get(("payments", day))) is not None
    ]
    usable = [
        item
        for item in payments
        if item.event_count > 0 and item.day.isoformat() not in blocked
    ]
    reliable = len(usable) == window.days
    values = {
        "revenue_kopecks": None,
        "payment_attempts": None,
        "successful_payments": None,
        "average_payment_rub": None,
        "failed_attempt_share": None,
    }
    if reliable:
        attempts = sum(item.event_count for item in usable)
        successful = sum(item.fields["successful"] for item in usable)
        failed = sum(item.fields["failed"] for item in usable)
        revenue = sum(item.fields["revenue_kopecks"] for item in usable)
        average = (
            (Decimal(revenue) / 100 / successful).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if successful
            else None
        )
        values = {
            "revenue_kopecks": revenue,
            "payment_attempts": attempts,
            "successful_payments": successful,
            "average_payment_rub": str(average) if average is not None else None,
            "failed_attempt_share": str(
                (Decimal(failed) / attempts).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP
                )
            )
            if attempts
            else None,
        }
    return {
        **window.to_dict(),
        "reliable": reliable,
        "cached_days": len(payments),
        "usable_days": len(usable),
        "metrics": values,
    }
