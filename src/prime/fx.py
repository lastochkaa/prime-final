"""Cached historical FX rates and daily-rounded currency equivalents."""

import json
import logging
import re
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from prime.periods import DateWindow
from prime.sources.cbr import ExchangeRate, RateUnavailable, fetch_rate
from prime.storage import Store

logger = logging.getLogger(__name__)


def currency_code(value: str) -> str:
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError("Invalid currency code")
    return code


class RateCache:
    """Independent FX cache inside the project's existing SQLite database."""

    def __init__(self, path: Path):
        self.store = Store(path)

    def initialize(self) -> None:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)

        with self.store.connect() as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS fx_rates (
                    requested_day TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (requested_day, currency)
                )
            """)

    def get(self, day: date, currency: str) -> ExchangeRate | None:
        code = currency_code(currency)

        with self.store.connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json
                FROM fx_rates
                WHERE requested_day = ? AND currency = ?
                """,
                (day.isoformat(), code),
            ).fetchone()

        if row is None:
            return None

        try:
            rate = ExchangeRate.from_dict(json.loads(row["payload_json"]))

            if rate.requested_day != day or rate.currency != code:
                raise ValueError("Cached rate does not match its key")

            return rate

        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            logger.warning(
                "Invalid cached FX rate requested_day=%s currency=%s error_type=%s",
                day,
                code,
                type(exc).__name__,
            )
            return None

    def save(self, rate: ExchangeRate) -> None:
        payload = json.dumps(
            rate.to_dict(),
            ensure_ascii=False,
            allow_nan=False,
        )

        with self.store.connect() as connection, connection:
            connection.execute(
                """
                INSERT INTO fx_rates (
                    requested_day,
                    currency,
                    payload_json
                )
                VALUES (?, ?, ?)
                ON CONFLICT (requested_day, currency)
                DO UPDATE SET payload_json = excluded.payload_json
                """,
                (
                    rate.requested_day.isoformat(),
                    rate.currency,
                    payload,
                ),
            )


def load_rates(
    days: Iterable[date],
    currency: str,
    db_path: Path,
    *,
    offline: bool = False,
    refresh: bool = False,
    fetcher: Callable[[date, str], ExchangeRate] | None = None,
) -> tuple[dict[date, ExchangeRate], dict[date, str]]:
    """Request only missing days; expected API failures remain optional."""
    if offline and refresh:
        raise ValueError("Offline and refresh cannot be combined")

    code = currency_code(currency)
    requested_days = sorted(set(days))

    if not requested_days:
        return {}, {}

    cache = RateCache(db_path)
    cache.initialize()

    rates = {}
    errors = {}
    reader = fetcher if fetcher is not None else fetch_rate

    for day in requested_days:
        cached = None if refresh else cache.get(day, code)

        if cached is not None:
            rates[day] = cached
            logger.info(
                "FX cache hit requested_day=%s currency=%s",
                day,
                code,
            )
            continue

        if offline:
            errors[day] = "FX rate is not cached in offline mode"
            logger.warning(
                "FX offline cache miss requested_day=%s currency=%s",
                day,
                code,
            )
            continue

        try:
            rate = reader(day, code)

            if rate.requested_day != day or rate.currency != code:
                raise RateUnavailable(
                    "Received rate does not match the requested day or currency"
                )

        except RateUnavailable as exc:
            errors[day] = str(exc)
            logger.warning(
                "FX unavailable requested_day=%s currency=%s reason=%s",
                day,
                code,
                exc,
            )
            continue

        cache.save(rate)
        rates[day] = rate

    return rates, errors


def convert_revenue(
    window: DateWindow,
    observations: dict,
    rates: dict[date, ExchangeRate],
    *,
    currency: str,
    payments_reliable: bool,
) -> dict:
    """Sum daily currency equivalents rounded HALF_UP to two decimals."""
    code = currency_code(currency)

    result = {
        "currency": code,
        "amount": None,
        "complete": False,
        "missing_days": [],
        "reason": "",
        "daily_amounts": {},
    }

    if not payments_reliable:
        return {
            **result,
            "reason": "Payment data for this period is unreliable",
        }

    days = [
        window.start.date() + timedelta(days=offset) for offset in range(window.days)
    ]

    if any(("payments", day) not in observations for day in days):
        return {
            **result,
            "reason": "Payment observations are missing",
        }

    missing = [day.isoformat() for day in days if day not in rates]

    if missing:
        return {
            **result,
            "missing_days": missing,
            "reason": "Some daily FX rates are unavailable",
        }

    daily = {}

    for day in days:
        rate = rates[day]

        if rate.requested_day != day or rate.currency != code:
            raise ValueError("FX rate does not match its day or currency")

        kopecks = observations[("payments", day)].fields["revenue_kopecks"]

        amount = (Decimal(kopecks) / Decimal("100") / rate.rub_per_unit).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )

        daily[day.isoformat()] = f"{amount:.2f}"

    total = sum(
        (Decimal(value) for value in daily.values()),
        Decimal("0.00"),
    )

    return {
        **result,
        "amount": f"{total:.2f}",
        "complete": True,
        "daily_amounts": daily,
    }


def attach_fx(
    period_metrics: dict,
    observations: dict,
    *,
    currency: str,
    db_path: Path,
    offline: bool = False,
    refresh: bool = False,
    fetcher: Callable[[date, str], ExchangeRate] | None = None,
) -> dict:
    """Enrich periods without changing the reliability of RUB metrics."""
    code = currency_code(currency)
    windows = {}
    required_days = set()

    for name, period in period_metrics.items():
        window = DateWindow(
            datetime.fromisoformat(period["start_inclusive"]),
            datetime.fromisoformat(period["end_exclusive"]),
        )
        windows[name] = window

        if period["reliable"]:
            required_days.update(
                window.start.date() + timedelta(days=offset)
                for offset in range(window.days)
            )

    rates, errors = load_rates(
        required_days,
        code,
        db_path,
        offline=offline,
        refresh=refresh,
        fetcher=fetcher,
    )

    for name, period in period_metrics.items():
        period["fx"] = convert_revenue(
            windows[name],
            observations,
            rates,
            currency=code,
            payments_reliable=period["reliable"],
        )

    if not required_days:
        status = "not_applicable"
    elif len(rates) == len(required_days):
        status = "complete"
    elif rates:
        status = "partial"
    else:
        status = "unavailable"

    return {
        "currency": code,
        "status": status,
        "mode": "offline" if offline else "online_with_cache",
        "required_days": [day.isoformat() for day in sorted(required_days)],
        "available_days": len(rates),
        "rates": {
            day.isoformat(): rate.to_dict() for day, rate in sorted(rates.items())
        },
        "errors": {day.isoformat(): reason for day, reason in sorted(errors.items())},
        "rounding": "Daily HALF_UP to 2 decimals, then sum",
    }
