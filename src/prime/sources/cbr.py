"""Historical CBR exchange rates with validation and bounded retries."""

import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Self

import requests

logger = logging.getLogger(__name__)

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"


class RateUnavailable(Exception):
    """External rate unavailable; the RUB report must remain usable."""


@dataclass(frozen=True)
class ExchangeRate:
    requested_day: date
    currency: str
    rate_date: date
    rub_per_unit: Decimal
    retrieved_at: datetime

    def __post_init__(self):
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("Currency must be a three-letter uppercase code")

        if self.rate_date > self.requested_day:
            raise ValueError("A future rate cannot be used")

        if not self.rub_per_unit.is_finite() or self.rub_per_unit <= 0:
            raise ValueError("Rate must be finite and positive")

        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("Retrieval time must be timezone-aware")

    def to_dict(self) -> dict:
        return {
            "requested_day": self.requested_day.isoformat(),
            "currency": self.currency,
            "rate_date": self.rate_date.isoformat(),
            "rub_per_unit": str(self.rub_per_unit),
            "retrieved_at": self.retrieved_at.astimezone(UTC).isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> Self:
        return cls(
            requested_day=date.fromisoformat(payload["requested_day"]),
            currency=payload["currency"],
            rate_date=date.fromisoformat(payload["rate_date"]),
            rub_per_unit=Decimal(payload["rub_per_unit"]),
            retrieved_at=datetime.fromisoformat(payload["retrieved_at"]),
        )


def parse_decimal(value: str | None) -> Decimal:
    """Handle decimal commas and whitespace without converting via float."""
    normalized = "".join((value or "").split()).replace(",", ".")
    result = Decimal(normalized)

    if not result.is_finite():
        raise ValueError("Nonfinite number in CBR response")

    return result


def parse_rate(
    content: bytes,
    requested_day: date,
    currency: str,
) -> ExchangeRate:
    """Parse XML bytes using its declared encoding."""
    currency = currency.strip().upper()

    try:
        root = ET.fromstring(content)

        if root.tag != "ValCurs":
            raise ValueError("Unexpected XML root")

        rate_date = datetime.strptime(
            root.attrib["Date"],
            "%d.%m.%Y",
        ).date()

        for item in root.findall("Valute"):
            if item.findtext("CharCode") != currency:
                continue

            nominal = parse_decimal(item.findtext("Nominal"))
            value = parse_decimal(item.findtext("Value"))

            if nominal <= 0 or nominal != nominal.to_integral_value():
                raise ValueError("Invalid currency nominal")

            if value <= 0:
                raise ValueError("Invalid currency value")

            unit_text = item.findtext("VunitRate")

            rate = (
                parse_decimal(unit_text)
                if unit_text and unit_text.strip()
                else value / nominal
            )

            return ExchangeRate(
                requested_day=requested_day,
                currency=currency,
                rate_date=rate_date,
                rub_per_unit=rate,
                retrieved_at=datetime.now(UTC),
            )

    except (
        ET.ParseError,
        KeyError,
        ValueError,
        InvalidOperation,
        ZeroDivisionError,
    ) as exc:
        raise RateUnavailable(f"Invalid CBR response: {type(exc).__name__}") from None

    raise RateUnavailable(f"Currency not found: {currency}")


def fetch_rate(
    requested_day: date,
    currency: str,
    *,
    max_attempts: int = 3,
) -> ExchangeRate:
    """Fetch one date; retry only temporary HTTP or connection failures."""
    currency = currency.strip().upper()

    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Invalid currency code")

    if not 1 <= max_attempts <= 3:
        raise ValueError("max_attempts must be between 1 and 3")

    for attempt in range(1, max_attempts + 1):
        logger.info(
            "CBR request requested_day=%s currency=%s attempt=%s",
            requested_day,
            currency,
            attempt,
        )

        try:
            with requests.get(
                CBR_URL,
                params={
                    "date_req": requested_day.strftime("%d/%m/%Y"),
                },
                timeout=(5, 10),
            ) as response:
                if response.status_code == 200:
                    try:
                        rate = parse_rate(
                            response.content,
                            requested_day,
                            currency,
                        )
                    except RateUnavailable:
                        logger.warning(
                            "CBR invalid response requested_day=%s currency=%s",
                            requested_day,
                            currency,
                        )
                        raise

                    logger.info(
                        "CBR rate received requested_day=%s rate_date=%s currency=%s",
                        requested_day,
                        rate.rate_date,
                        currency,
                    )
                    return rate

                reason = f"HTTP {response.status_code}"
                retryable = (
                    response.status_code == 429 or 500 <= response.status_code <= 599
                )

        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
            retryable = True

        except requests.RequestException as exc:
            reason = type(exc).__name__
            retryable = False

        logger.warning(
            "CBR request failed requested_day=%s currency=%s attempt=%s reason=%s",
            requested_day,
            currency,
            attempt,
            reason,
        )

        if not retryable or attempt == max_attempts:
            raise RateUnavailable(f"{reason}; attempts={attempt}") from None

        time.sleep(attempt)

    raise AssertionError("Unreachable retry state")
