from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import requests

from prime.sources import cbr
from prime.sources.cbr import (
    CBR_URL,
    ExchangeRate,
    RateUnavailable,
    fetch_rate,
    parse_rate,
)

REQUESTED_DAY = date(2026, 6, 9)


def make_xml(
    *,
    currency="CNY",
    nominal="1",
    value="10,7826",
    unit_rate="10,7826",
    rate_date="09.06.2026",
):
    unit_element = (
        f"<VunitRate>{unit_rate}</VunitRate>" if unit_rate is not None else ""
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<ValCurs Date="{rate_date}">'
        '<Valute ID="TEST">'
        f"<CharCode>{currency}</CharCode>"
        f"<Nominal>{nominal}</Nominal>"
        f"<Value>{value}</Value>"
        f"{unit_element}"
        "</Valute>"
        "</ValCurs>"
    ).encode()


@pytest.fixture
def pauses(monkeypatch):
    """Record retry delays without actually waiting."""
    recorded = []
    monkeypatch.setattr(cbr.time, "sleep", recorded.append)
    return recorded


def test_parse_rate_preserves_decimal_precision():
    rate = parse_rate(make_xml(), REQUESTED_DAY, "CNY")

    assert rate.requested_day == REQUESTED_DAY
    assert rate.rate_date == REQUESTED_DAY
    assert rate.currency == "CNY"
    assert rate.rub_per_unit == Decimal("10.7826")


def test_nominal_is_used_when_unit_rate_is_absent():
    rate = parse_rate(
        make_xml(
            currency="JPY",
            nominal="100",
            value="63,5671",
            unit_rate=None,
        ),
        REQUESTED_DAY,
        "JPY",
    )

    assert rate.rub_per_unit == Decimal("0.635671")


def test_weekend_preserves_requested_and_effective_dates():
    rate = parse_rate(
        make_xml(rate_date="06.06.2026"),
        date(2026, 6, 7),
        "CNY",
    )

    assert rate.requested_day == date(2026, 6, 7)
    assert rate.rate_date == date(2026, 6, 6)


def test_future_rate_is_rejected():
    with pytest.raises(RateUnavailable):
        parse_rate(
            make_xml(rate_date="10.06.2026"),
            REQUESTED_DAY,
            "CNY",
        )


@pytest.mark.parametrize(
    "content",
    [
        b"not XML",
        b"<html>Access denied</html>",
        make_xml(value="NaN"),
        make_xml(nominal="0"),
        make_xml(nominal="0.5"),
        make_xml(unit_rate="-1"),
        make_xml(unit_rate="Infinity"),
        make_xml(currency="USD"),
    ],
)
def test_invalid_response_is_not_a_valid_rate(content):
    with pytest.raises(RateUnavailable):
        parse_rate(content, REQUESTED_DAY, "CNY")


def test_rate_can_be_serialized_without_float():
    original = ExchangeRate(
        requested_day=REQUESTED_DAY,
        currency="CNY",
        rate_date=REQUESTED_DAY,
        rub_per_unit=Decimal("10.7826"),
        retrieved_at=datetime(2026, 12, 1, tzinfo=UTC),
    )

    payload = original.to_dict()

    assert payload["rub_per_unit"] == "10.7826"
    assert ExchangeRate.from_dict(payload) == original


@pytest.mark.parametrize(
    "status,expected_calls,expected_pauses",
    [
        (503, 3, [1, 2]),
        (429, 3, [1, 2]),
        (403, 1, []),
        (404, 1, []),
    ],
)
def test_http_errors_have_bounded_retries(
    requests_mock,
    pauses,
    status,
    expected_calls,
    expected_pauses,
):
    mocked = requests_mock.get(CBR_URL, status_code=status)

    with pytest.raises(RateUnavailable):
        fetch_rate(REQUESTED_DAY, "CNY")

    assert mocked.call_count == expected_calls
    assert pauses == expected_pauses


@pytest.mark.parametrize(
    "error",
    [requests.Timeout, requests.ConnectionError],
)
def test_temporary_network_errors_are_retried(
    requests_mock,
    pauses,
    error,
):
    mocked = requests_mock.get(CBR_URL, exc=error)

    with pytest.raises(RateUnavailable):
        fetch_rate(REQUESTED_DAY, "CNY")

    assert mocked.call_count == 3
    assert pauses == [1, 2]


def test_success_after_temporary_error(
    requests_mock,
    pauses,
):
    mocked = requests_mock.get(
        CBR_URL,
        [
            {"status_code": 503},
            {"status_code": 200, "content": make_xml()},
        ],
    )

    rate = fetch_rate(REQUESTED_DAY, "CNY")

    assert rate.rub_per_unit == Decimal("10.7826")
    assert mocked.call_count == 2
    assert pauses == [1]


def test_invalid_xml_is_not_retried(
    requests_mock,
    pauses,
):
    mocked = requests_mock.get(
        CBR_URL,
        status_code=200,
        content=b"<html>Not a rate response</html>",
    )

    with pytest.raises(RateUnavailable):
        fetch_rate(REQUESTED_DAY, "CNY")

    assert mocked.call_count == 1
    assert pauses == []


def test_request_uses_requested_historical_day(
    requests_mock,
    pauses,
):
    mocked = requests_mock.get(
        CBR_URL,
        status_code=200,
        content=make_xml(),
    )

    rate = fetch_rate(REQUESTED_DAY, "cny")

    assert rate.currency == "CNY"
    assert mocked.call_count == 1
    assert requests_mock.request_history[0].qs["date_req"] == ["09/06/2026"]
    assert pauses == []
