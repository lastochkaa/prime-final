"""Historical alert rules and incident transitions, independent of delivery."""

from datetime import date, timedelta
from fractions import Fraction
from statistics import median

from prime.config import Settings
from prime.models import Observation, SubscriptionDay
from prime.quality import check_day, check_subscription_day

INCIDENT_LOOKBACK = 7


def daily_inputs(
    start: date,
    end: date,
    observations: dict[tuple[str, date], Observation],
    subscriptions: dict[date, SubscriptionDay],
    settings: Settings,
) -> dict:
    """Return only quality-approved business values, plus explicit quality gaps."""
    inputs = {}
    for offset in range((end - start).days):
        day = start + timedelta(days=offset)
        payment = observations.get(("payments", day))
        subscription = subscriptions.get(day)
        payment_errors = [
            finding.code
            for finding in check_day(day, observations, settings)
            if finding.blocks_metrics
        ]
        subscription_errors = [
            finding.code
            for finding in check_subscription_day(day, subscriptions, observations)
            if finding.blocks_metrics
        ]
        values = {
            "revenue_drop": None,
            "payment_failure": None,
            "mass_cancellations": None,
            "cancellations_by_channel": {},
            "payment_quality": payment_errors,
            "subscription_quality": subscription_errors,
        }
        if payment is not None and not payment_errors:
            values["revenue_drop"] = payment.fields["revenue_kopecks"]
            values["payment_failure"] = Fraction(
                10000 * payment.fields["failed"], payment.event_count
            )
        if subscription is not None and not subscription_errors:
            values["mass_cancellations"] = subscription.total("cancelled_subscriptions")
            values["cancellations_by_channel"] = {
                entry.channel: entry.cancelled_subscriptions
                for entry in subscription.channels
            }
        inputs[day] = values
    return inputs


def evaluate_day(day: date, inputs: dict, settings: Settings) -> dict[str, dict]:
    """Compare with up to four earlier matching weekdays; never use future data."""
    current = inputs[day]
    rules = {
        "mass_cancellations": "subscriptions",
        "payment_failure": "payments",
        "revenue_drop": "payments",
    }
    assessments = {}
    for rule, scope in rules.items():
        value = current[rule]
        assessments[rule] = result = {"state": "blocked_quality", "scope": scope}
        if value is None:
            continue
        history = []
        for weeks in range(1, 5):
            previous = inputs.get(day - timedelta(weeks=weeks))
            if previous is not None and previous[rule] is not None:
                history.append(previous)
        result.update(state="insufficient_history", samples=len(history))
        if len(history) < 3:
            continue
        baseline = median(Fraction(item[rule]) for item in history)
        if rule == "mass_cancellations":
            threshold = max(3 * baseline, baseline + settings.alert_cancel_increase)
            triggered = value >= threshold
            channels = current["cancellations_by_channel"]
            if channels and value:
                leader = max(channels, key=channels.get)
                result.update(
                    leading_channel=leader, channel_cancellations=channels[leader]
                )
        elif rule == "payment_failure":
            threshold = max(
                baseline * Fraction(3, 2),
                baseline + settings.alert_failure_increase_bps,
            )
            triggered = value >= threshold
        else:
            threshold = baseline * Fraction(
                100 - settings.alert_revenue_drop_percent, 100
            )
            triggered = baseline > 0 and value <= threshold
        result.update(
            state="triggered" if triggered else "normal",
            value=value if isinstance(value, int) else round(float(value), 2),
            baseline=round(float(baseline), 2),
            threshold=round(float(threshold), 2),
        )
    for key in ("payment_quality", "subscription_quality"):
        assessments[key] = {
            "state": "triggered" if current[key] else "normal",
            "scope": "quality",
            "findings": current[key],
        }
    return assessments


def incident_transitions(day: date, assessments: dict) -> dict[str, dict]:
    """Join repeats until a normal reading; unknown days bridge up to a week."""
    result = {}
    for rule, finding in assessments[day].items():
        state = finding["state"]
        previous = None
        if state in {"triggered", "normal"}:
            for offset in range(1, INCIDENT_LOOKBACK + 1):
                earlier = assessments.get(day - timedelta(days=offset), {}).get(rule)
                if earlier and earlier["state"] in {"normal", "triggered"}:
                    previous = earlier["state"]
                    break
            if state == "triggered":
                state = "ongoing" if previous == "triggered" else "opened"
            elif previous == "triggered":
                state = "resolved"
        result[rule] = {**finding, "state": state}
        if state == "opened":
            result[rule]["notification_key"] = f"{rule}:{day.isoformat()}"
    return result
