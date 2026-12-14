import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from prime.config import load_settings
from prime.models import (
    SOURCES,
    Observation,
    SubscriptionChannelDay,
    SubscriptionDay,
)
from prime.sources.cbr import ExchangeRate


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("PRIME_") or key.startswith("TELEGRAM_"):
            monkeypatch.delenv(key, raising=False)
    return load_settings(tmp_path)


class FixtureSource:
    """Synthetic source used only in tests, never a production fallback."""

    def __init__(self):
        self.calls = []
        self.subscription_calls = []
        self.transform = lambda items: items
        self.subscription_transform = lambda items: items

    def fetch(self, window):
        self.calls.append(window)
        items = []
        for offset in range(window.days):
            day = window.start.date() + timedelta(days=offset)
            for source in SOURCES:
                items.append(
                    Observation(
                        source=source,
                        day=day,
                        event_count=100,
                        first_event=datetime(
                            day.year, day.month, day.day, 0, 5, tzinfo=UTC
                        ),
                        last_event=datetime(
                            day.year, day.month, day.day, 23, 55, tzinfo=UTC
                        ),
                        retrieved_at=datetime(2026, 12, 1, tzinfo=UTC),
                        fields={
                            "successful": 90,
                            "failed": 8,
                            "refunded": 2,
                            "revenue_kopecks": 2700000,
                            "invalid_amounts": 0,
                            "invalid_statuses": 0,
                        }
                        if source == "payments"
                        else {},
                    )
                )
        return self.transform(items)

    def fetch_subscriptions(self, window):
        self.subscription_calls.append(window)
        items = []
        for offset in range(window.days):
            day = window.start.date() + timedelta(days=offset)
            active = 100000 + (day - datetime(2025, 1, 6).date()).days
            items.append(
                SubscriptionDay(
                    day,
                    (
                        SubscriptionChannelDay(
                            "organic",
                            active_start=active,
                            active_end=active + 1,
                            new_subscriptions=2,
                            cancelled_subscriptions=1,
                        ),
                    ),
                    datetime(2026, 12, 1, tzinfo=UTC),
                )
            )
        return self.subscription_transform(items)


@pytest.fixture
def fixture_source():
    return FixtureSource()


@pytest.fixture(autouse=True)
def fake_fx_api(monkeypatch):
    """Pipeline tests use synthetic FX, never the real CBR website."""

    def reader(day, currency):
        return ExchangeRate(
            requested_day=day,
            currency=currency,
            rate_date=day,
            rub_per_unit=Decimal("10"),
            retrieved_at=datetime(2026, 12, 1, tzinfo=UTC),
        )

    monkeypatch.setattr("prime.fx.fetch_rate", reader)
