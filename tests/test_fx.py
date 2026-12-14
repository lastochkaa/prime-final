from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from prime.fx import RateCache, convert_revenue, load_rates
from prime.pipeline import date_window
from prime.sources.cbr import ExchangeRate, RateUnavailable

DAY = date(2026, 6, 9)


def make_rate(day=DAY, currency="CNY", value="10"):
    return ExchangeRate(
        requested_day=day,
        currency=currency,
        rate_date=day,
        rub_per_unit=Decimal(value),
        retrieved_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_cache_saves_exact_decimal_and_replaces_without_duplicates(tmp_path):
    cache = RateCache(tmp_path / "rates.sqlite3")
    cache.initialize()

    cache.save(make_rate(value="10.7826"))
    assert cache.get(DAY, "CNY").rub_per_unit == Decimal("10.7826")

    cache.save(make_rate(value="11"))
    assert cache.get(DAY, "CNY").rub_per_unit == Decimal("11")

    with cache.store.connect() as connection:
        count = connection.execute("SELECT COUNT(*) FROM fx_rates").fetchone()[0]

    assert count == 1


def test_requested_day_and_currency_form_the_key(tmp_path):
    cache = RateCache(tmp_path / "rates.sqlite3")
    cache.initialize()

    cache.save(make_rate(currency="CNY", value="10"))
    cache.save(make_rate(currency="USD", value="80"))

    assert cache.get(DAY, "CNY").rub_per_unit == Decimal("10")
    assert cache.get(DAY, "USD").rub_per_unit == Decimal("80")


def test_repeat_makes_no_fetch_calls(tmp_path):
    calls = []

    def fetcher(day, currency):
        calls.append(day)
        return make_rate(day, currency)

    path = tmp_path / "rates.sqlite3"

    first, errors = load_rates([DAY], "CNY", path, fetcher=fetcher)
    second, repeated_errors = load_rates([DAY], "CNY", path, fetcher=fetcher)

    assert not errors
    assert not repeated_errors
    assert first == second
    assert calls == [DAY]


def test_recovery_requests_only_the_missing_day(tmp_path):
    other = date(2026, 6, 8)
    calls = []
    fail = True

    def fetcher(day, currency):
        calls.append(day)
        if day == DAY and fail:
            raise RateUnavailable("HTTP 503")
        return make_rate(day, currency)

    path = tmp_path / "rates.sqlite3"

    rates, errors = load_rates([other, DAY], "CNY", path, fetcher=fetcher)

    assert set(rates) == {other}
    assert set(errors) == {DAY}

    fail = False
    calls.clear()

    rates, errors = load_rates([other, DAY], "CNY", path, fetcher=fetcher)

    assert set(rates) == {other, DAY}
    assert not errors
    assert calls == [DAY]


def test_offline_missing_rate_never_calls_fetcher(tmp_path):
    def forbidden(day, currency):
        raise AssertionError("Offline requested external data")

    rates, errors = load_rates(
        [DAY],
        "CNY",
        tmp_path / "rates.sqlite3",
        offline=True,
        fetcher=forbidden,
    )

    assert not rates
    assert DAY in errors


def test_refresh_replaces_existing_rate(tmp_path):
    path = tmp_path / "rates.sqlite3"

    load_rates(
        [DAY],
        "CNY",
        path,
        fetcher=lambda day, currency: make_rate(day, currency, "10"),
    )

    rates, errors = load_rates(
        [DAY],
        "CNY",
        path,
        refresh=True,
        fetcher=lambda day, currency: make_rate(day, currency, "12"),
    )

    assert not errors
    assert rates[DAY].rub_per_unit == Decimal("12")


def test_each_day_uses_its_own_rate(tmp_path):
    first = date(2026, 6, 8)
    second = DAY

    observations = {
        ("payments", first): SimpleNamespace(fields={"revenue_kopecks": 100000}),
        ("payments", second): SimpleNamespace(fields={"revenue_kopecks": 100000}),
    }
    rates = {
        first: make_rate(first, value="10"),
        second: make_rate(second, value="20"),
    }

    result = convert_revenue(
        date_window(first, date(2026, 6, 10)),
        observations,
        rates,
        currency="CNY",
        payments_reliable=True,
    )

    assert result["complete"]
    assert result["amount"] == "150.00"
    assert result["daily_amounts"] == {
        "2026-06-08": "100.00",
        "2026-06-09": "50.00",
    }


def test_missing_rate_does_not_publish_partial_period():
    first = date(2026, 6, 8)
    observations = {
        ("payments", first): SimpleNamespace(fields={"revenue_kopecks": 100000}),
        ("payments", DAY): SimpleNamespace(fields={"revenue_kopecks": 100000}),
    }

    result = convert_revenue(
        date_window(first, date(2026, 6, 10)),
        observations,
        {first: make_rate(first)},
        currency="CNY",
        payments_reliable=True,
    )

    assert result["amount"] is None
    assert not result["complete"]
    assert result["missing_days"] == ["2026-06-09"]


def test_unreliable_payments_are_not_converted():
    result = convert_revenue(
        date_window(DAY, date(2026, 6, 10)),
        {},
        {DAY: make_rate()},
        currency="CNY",
        payments_reliable=False,
    )

    assert result["amount"] is None
    assert "unreliable" in result["reason"]


def test_week_total_equals_sum_of_daily_rounded_amounts():
    first = date(2026, 6, 8)
    observations = {
        ("payments", day): SimpleNamespace(fields={"revenue_kopecks": 1})
        for day in (first, DAY)
    }
    rates = {day: make_rate(day, value="3") for day in (first, DAY)}

    result = convert_revenue(
        date_window(first, date(2026, 6, 10)),
        observations,
        rates,
        currency="CNY",
        payments_reliable=True,
    )

    assert result["complete"]
    assert result["amount"] == "0.00"
    assert set(result["daily_amounts"].values()) == {"0.00"}


def test_wrong_currency_is_not_silently_used():
    observations = {
        ("payments", DAY): SimpleNamespace(fields={"revenue_kopecks": 100000})
    }

    with pytest.raises(ValueError, match="currency"):
        convert_revenue(
            date_window(DAY, date(2026, 6, 10)),
            observations,
            {DAY: make_rate(currency="USD")},
            currency="CNY",
            payments_reliable=True,
        )
