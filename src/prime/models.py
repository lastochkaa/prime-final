"""Source observations preserve evidence of missing days separately from metrics."""

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Self

SOURCES = ("payments", "transactions", "service_usage", "support_tickets")
PAYMENT_FIELDS = (
    "successful",
    "failed",
    "refunded",
    "revenue_kopecks",
    "invalid_amounts",
    "invalid_statuses",
)


@dataclass(frozen=True)
class Observation:
    source: str
    day: date
    event_count: int
    first_event: datetime | None
    last_event: datetime | None
    retrieved_at: datetime
    fields: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        if self.source not in SOURCES:
            raise ValueError("Unsupported observation source")
        if self.event_count < 0:
            raise ValueError("Event count cannot be negative")
        for timestamp in (self.first_event, self.last_event, self.retrieved_at):
            if timestamp is not None and (
                timestamp.tzinfo is None or timestamp.utcoffset() is None
            ):
                raise ValueError("Observation timestamps must be timezone-aware")
        if (self.first_event is None) != (self.last_event is None):
            raise ValueError("Both event boundaries must be present or absent")
        if self.event_count == 0:
            if self.first_event is not None:
                raise ValueError("An empty day cannot contain event boundaries")
        elif self.first_event is None:
            raise ValueError("A nonempty day requires event boundaries")
        if self.first_event is not None:
            if self.first_event > self.last_event:
                raise ValueError("Invalid event interval")
            for timestamp in (self.first_event, self.last_event):
                if timestamp.astimezone(UTC).date() != self.day:
                    raise ValueError("Event does not belong to its UTC day")
        if self.source == "payments" and set(self.fields) != set(PAYMENT_FIELDS):
            raise ValueError("Incomplete payment observation")

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "day": self.day.isoformat(),
            "event_count": self.event_count,
            "first_event": self.first_event.astimezone(UTC).isoformat()
            if self.first_event
            else None,
            "last_event": self.last_event.astimezone(UTC).isoformat()
            if self.last_event
            else None,
            "retrieved_at": self.retrieved_at.astimezone(UTC).isoformat(),
            "fields": self.fields,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> Self:
        return cls(
            source=payload["source"],
            day=date.fromisoformat(payload["day"]),
            event_count=payload["event_count"],
            first_event=datetime.fromisoformat(payload["first_event"])
            if payload["first_event"]
            else None,
            last_event=datetime.fromisoformat(payload["last_event"])
            if payload["last_event"]
            else None,
            retrieved_at=datetime.fromisoformat(payload["retrieved_at"]),
            fields=payload["fields"],
        )


@dataclass(frozen=True)
class SubscriptionChannelDay:
    """Counts of subscriptions, not members or unique customers."""

    channel: str
    active_start: int
    active_end: int
    new_subscriptions: int
    cancelled_subscriptions: int
    invalid_intervals: int = 0
    missing_owners: int = 0


@dataclass(frozen=True)
class SubscriptionDay:
    day: date
    channels: tuple[SubscriptionChannelDay, ...]
    retrieved_at: datetime

    def __post_init__(self):
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("Subscription retrieval time must be timezone-aware")
        names = [item.channel for item in self.channels]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate subscription channel")

    def total(self, field_name: str) -> int:
        return sum(getattr(item, field_name) for item in self.channels)

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "channels": [asdict(item) for item in self.channels],
            "retrieved_at": self.retrieved_at.astimezone(UTC).isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> Self:
        return cls(
            day=date.fromisoformat(payload["day"]),
            channels=tuple(
                SubscriptionChannelDay(**item) for item in payload["channels"]
            ),
            retrieved_at=datetime.fromisoformat(payload["retrieved_at"]),
        )
