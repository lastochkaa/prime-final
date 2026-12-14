"""Exact payment metrics and historical closing stocks of subscriptions."""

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
    blocked = {
        item.day
        for item in checks
        if item.blocks_metrics and item.metric_scope in ("payments", "all")
    }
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


def subscription_metrics(window, subscriptions, checks) -> dict:
    days = [
        window.start.date() + timedelta(days=offset) for offset in range(window.days)
    ]
    blocked = {
        item.day
        for item in checks
        if item.blocks_metrics and item.metric_scope in ("subscriptions", "all")
    }
    cached = [subscriptions[day] for day in days if day in subscriptions]
    usable = [item for item in cached if item.day.isoformat() not in blocked]
    reliable = len(usable) == window.days
    values = {
        "active_subscriptions": None,
        "new_subscriptions": None,
        "cancelled_subscriptions": None,
    }
    channels = []
    if reliable:
        values = {
            "active_subscriptions": usable[-1].total("active_end"),
            "new_subscriptions": sum(
                item.total("new_subscriptions") for item in usable
            ),
            "cancelled_subscriptions": sum(
                item.total("cancelled_subscriptions") for item in usable
            ),
        }
        names = sorted({entry.channel for item in usable for entry in item.channels})
        first = {item.channel: item for item in usable[0].channels}
        last = {item.channel: item for item in usable[-1].channels}
        for name in names:
            entries = [
                entry
                for item in usable
                for entry in item.channels
                if entry.channel == name
            ]
            channels.append(
                {
                    "channel": name,
                    "active_start": first[name].active_start if name in first else 0,
                    "active_subscriptions": last[name].active_end
                    if name in last
                    else 0,
                    "new_subscriptions": sum(
                        item.new_subscriptions for item in entries
                    ),
                    "cancelled_subscriptions": sum(
                        item.cancelled_subscriptions for item in entries
                    ),
                }
            )
        for field in values:
            if sum(item[field] for item in channels) != values[field]:
                raise ValueError("Subscription channel totals do not reconcile")
    return {
        "reliable": reliable,
        "cached_days": len(cached),
        "usable_days": len(usable),
        "metrics": values,
        "channels": channels,
    }
