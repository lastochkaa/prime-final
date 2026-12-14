from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from prime.pipeline import generate_report
from prime.sources.cbr import ExchangeRate, RateUnavailable
from prime.storage import Store

REPORT_DAY = date(2026, 6, 10)
EVENT_DAY = REPORT_DAY - timedelta(days=1)


def make_rate(day, currency):
    return ExchangeRate(
        requested_day=day,
        currency=currency,
        rate_date=day,
        rub_per_unit=Decimal("10"),
        retrieved_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_pipeline_requests_only_historical_report_days(settings, fixture_source):
    calls = []

    def fetcher(day, currency):
        calls.append(day)
        return make_rate(day, currency)

    report = generate_report(
        settings,
        REPORT_DAY,
        source=fixture_source,
        fx_fetcher=fetcher,
    )

    assert set(calls) == {
        REPORT_DAY - timedelta(days=offset) for offset in range(1, 15)
    }
    assert REPORT_DAY not in calls
    assert report["fx"]["status"] == "complete"

    day = report["periods"]["day"]
    week = report["periods"]["week"]

    assert day["fx"]["amount"] == "2700.00"
    assert week["fx"]["amount"] == "18900.00"


def test_cbr_failure_keeps_rub_and_subscription_metrics(settings, fixture_source):
    def unavailable(day, currency):
        raise RateUnavailable("HTTP 503")

    report = generate_report(
        settings,
        REPORT_DAY,
        source=fixture_source,
        fx_fetcher=unavailable,
    )

    day = report["periods"]["day"]

    assert report["status"] == "degraded"
    assert report["fx"]["status"] == "unavailable"
    assert day["reliable"]
    assert day["subscription_quality"]["reliable"]
    assert day["metrics"]["revenue_kopecks"] == 2700000
    assert day["metrics"]["active_subscriptions"] is not None
    assert day["fx"]["amount"] is None
    assert report["factors"]["available"]
    assert "Historical CBR exchange rates" in report["markdown"]
    assert "HTTP 503" in report["markdown"]


def test_recovery_fetches_only_missing_rate(settings, fixture_source):
    calls = []
    fail = True

    def fetcher(day, currency):
        calls.append(day)

        if day == EVENT_DAY and fail:
            raise RateUnavailable("HTTP 503")

        return make_rate(day, currency)

    first = generate_report(
        settings,
        REPORT_DAY,
        source=fixture_source,
        fx_fetcher=fetcher,
    )

    assert first["fx"]["status"] == "partial"
    assert first["periods"]["day"]["fx"]["amount"] is None

    fail = False
    calls.clear()

    recovered = generate_report(
        settings,
        REPORT_DAY,
        source=fixture_source,
        fx_fetcher=fetcher,
    )

    assert calls == [EVENT_DAY]
    assert recovered["fx"]["status"] == "complete"
    assert recovered["periods"]["day"]["fx"]["amount"] == "2700.00"

    assert first["periods"]["day"]["metrics"] == recovered["periods"]["day"]["metrics"]


def test_offline_repeat_never_fetches_fx(settings, fixture_source):
    first = generate_report(
        settings,
        REPORT_DAY,
        source=fixture_source,
    )

    def forbidden(day, currency):
        raise AssertionError("Offline attempted an HTTP request")

    repeated = generate_report(
        settings,
        REPORT_DAY,
        offline=True,
        fx_fetcher=forbidden,
    )

    assert repeated["fx"]["mode"] == "offline"
    assert first["periods"] == repeated["periods"]


def test_missing_offline_fx_is_optional_not_a_core_cache_failure(
    settings, fixture_source
):
    generate_report(settings, REPORT_DAY, source=fixture_source)

    store = Store(settings.db_path)

    with store.connect() as connection, connection:
        connection.execute("DELETE FROM fx_rates")

    def forbidden(day, currency):
        raise AssertionError("Offline attempted an HTTP request")

    report = generate_report(
        settings,
        REPORT_DAY,
        offline=True,
        fx_fetcher=forbidden,
    )

    day = report["periods"]["day"]

    assert report["fx"]["status"] == "unavailable"
    assert day["metrics"]["revenue_kopecks"] == 2700000
    assert day["reliable"]
    assert day["fx"]["amount"] is None
