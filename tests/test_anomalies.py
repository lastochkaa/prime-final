from datetime import date, timedelta
from fractions import Fraction

import pytest

from prime.anomalies import evaluate_day, incident_transitions
from prime.history import audit_alerts, prepare_history
from prime.pipeline import CacheMiss, generate_report
from prime.storage import Store

DAY = date(2026, 8, 22)


def sample(**changes):
    return {
        "mass_cancellations": 250,
        "payment_failure": Fraction(300),
        "revenue_drop": 200_000_000,
        "cancellations_by_channel": {"organic": 250},
        "payment_quality": [],
        "subscription_quality": [],
        **changes,
    }


def test_three_rules_and_channel_use_prior_weekdays_only(settings):
    inputs = {DAY - timedelta(weeks=week): sample() for week in range(1, 5)}
    inputs[DAY + timedelta(days=7)] = sample(mass_cancellations=900_000)
    inputs[DAY - timedelta(days=1)] = sample(mass_cancellations=900_000)
    inputs[DAY] = sample(
        mass_cancellations=13_967,
        payment_failure=Fraction(600),
        revenue_drop=140_000_000,
        cancellations_by_channel={"partner_telecom": 13_463, "without_channel": 284},
    )
    results = evaluate_day(DAY, inputs, settings)
    assert results["mass_cancellations"]["baseline"] == 250
    assert results["mass_cancellations"]["leading_channel"] == "partner_telecom"
    for rule in ("mass_cancellations", "payment_failure", "revenue_drop"):
        assert results[rule]["state"] == "triggered"


def test_bad_payments_do_not_mask_independent_subscription_signal(settings):
    inputs = {DAY - timedelta(weeks=week): sample() for week in range(1, 5)}
    inputs[DAY] = sample(
        payment_failure=None,
        revenue_drop=None,
        mass_cancellations=13_967,
        payment_quality=["payments_present"],
    )
    results = evaluate_day(DAY, inputs, settings)
    assert results["revenue_drop"]["state"] == "blocked_quality"
    assert results["payment_failure"]["state"] == "blocked_quality"
    assert results["payment_quality"]["state"] == "triggered"
    assert results["mass_cancellations"]["state"] == "triggered"


def test_bad_baseline_days_are_excluded_without_inventing_zeros(settings):
    inputs = {DAY - timedelta(weeks=week): sample() for week in range(1, 5)}
    for week in (1, 2):
        inputs[DAY - timedelta(weeks=week)] = sample(revenue_drop=None)
    inputs[DAY] = sample(revenue_drop=100)
    result = evaluate_day(DAY, inputs, settings)
    assert result["revenue_drop"]["state"] == "insufficient_history"
    assert result["revenue_drop"]["samples"] == 2


def test_incident_continues_across_unknown_day_then_resolves_and_reopens():
    states = ["triggered", "blocked_quality", "triggered", "normal", "triggered"]
    assessments = {
        DAY + timedelta(days=offset): {"rule": {"state": state}}
        for offset, state in enumerate(states)
    }
    assert [
        incident_transitions(day, assessments)["rule"]["state"] for day in assessments
    ] == ["opened", "blocked_quality", "ongoing", "resolved", "opened"]
    opened = incident_transitions(DAY, assessments)["rule"]
    assert opened["notification_key"] == f"rule:{DAY.isoformat()}"
    repeat = incident_transitions(DAY + timedelta(days=2), assessments)["rule"]
    assert "notification_key" not in repeat


def test_audit_and_report_agree_without_audit_writing_state(settings, fixture_source):
    start = DAY - timedelta(days=42)
    prepare_history(settings, start, DAY, source=fixture_source)
    store = Store(settings.db_path)
    before = store.summary()
    audit = audit_alerts(settings, DAY, DAY)
    assert not audit["events"]
    assert audit["counts"]["mass_cancellations"] == {"normal": 1}
    assert store.summary() == before
    report = generate_report(settings, DAY + timedelta(days=1), offline=True)
    assert all(finding["state"] == "normal" for finding in report["alerts"].values())
    assert "No incidents on this event day" in report["markdown"]


def test_audit_rejects_missing_source_history(settings, fixture_source):
    prepare_history(settings, DAY, DAY, source=fixture_source)
    with pytest.raises(CacheMiss, match="Incomplete"):
        audit_alerts(settings, DAY, DAY)
