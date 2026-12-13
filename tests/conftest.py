import os
from datetime import UTC, datetime, timedelta

import pytest

from prime.config import load_settings
from prime.models import SOURCES, Observation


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
        self.transform = lambda items: items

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


@pytest.fixture
def fixture_source():
    return FixtureSource()
