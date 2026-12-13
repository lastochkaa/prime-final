"""Explicit UTC windows; no dependence on the computer's current date."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

HISTORY_START = date(2025, 1, 6)
HISTORY_END = date(2026, 8, 30)


@dataclass(frozen=True)
class DateWindow:
    """A nonempty half-open interval of complete UTC calendar days."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        for boundary in (self.start, self.end):
            if boundary.tzinfo is None or boundary.utcoffset() != timedelta(0):
                raise ValueError("Window boundaries must be UTC-aware")
            if boundary.timetz().replace(tzinfo=None) != time.min:
                raise ValueError("Window boundaries must be midnight")
        if self.start >= self.end:
            raise ValueError("Window start must precede its end")

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    def to_dict(self) -> dict[str, str | int]:
        return {
            "start_inclusive": self.start.isoformat(),
            "end_exclusive": self.end.isoformat(),
            "days": self.days,
        }


@dataclass(frozen=True)
class ReportPeriods:
    report_date: date
    day: DateWindow
    week: DateWindow
    previous_week: DateWindow
    has_full_comparison_history: bool

    def to_dict(self) -> dict:
        return {
            "report_date": self.report_date.isoformat(),
            "timezone": "UTC",
            "day": self.day.to_dict(),
            "week": self.week.to_dict(),
            "previous_week": self.previous_week.to_dict(),
            "has_full_comparison_history": self.has_full_comparison_history,
        }


def report_periods(
    report_date: date,
    history_start: date = HISTORY_START,
    history_end: date = HISTORY_END,
) -> ReportPeriods:
    """Report D describes D-1, [D-7, D), and [D-14, D-7)."""
    if history_start > history_end:
        raise ValueError("History start must not follow history end")
    if not history_start < report_date <= history_end + timedelta(days=1):
        raise ValueError("Report date is outside the configured source history")

    cutoff = datetime.combine(report_date, time.min, tzinfo=UTC)
    day = DateWindow(cutoff - timedelta(days=1), cutoff)
    week = DateWindow(cutoff - timedelta(days=7), cutoff)
    previous_week = DateWindow(
        cutoff - timedelta(days=14),
        cutoff - timedelta(days=7),
    )
    return ReportPeriods(
        report_date=report_date,
        day=day,
        week=week,
        previous_week=previous_week,
        has_full_comparison_history=previous_week.start.date() >= history_start,
    )
