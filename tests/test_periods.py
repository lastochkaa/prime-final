from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from prime.periods import DateWindow, report_periods


def test_report_uses_previous_day_and_two_nonoverlapping_weeks():
    periods = report_periods(date(2026, 8, 24))
    assert periods.day.start == datetime(2026, 8, 23, tzinfo=UTC)
    assert periods.day.end == datetime(2026, 8, 24, tzinfo=UTC)
    assert periods.week.start.date() == date(2026, 8, 17)
    assert periods.previous_week.start.date() == date(2026, 8, 10)
    assert periods.previous_week.end == periods.week.start
    assert periods.week.end == periods.day.end
    assert periods.day.days == 1
    assert periods.week.days == periods.previous_week.days == 7
    assert periods.has_full_comparison_history


@pytest.mark.parametrize(
    "day",
    [
        date(2026, 3, 2),
        date(2026, 4, 15),
        date(2026, 4, 16),
        date(2026, 4, 17),
        date(2026, 6, 10),
        date(2026, 8, 23),
        date(2026, 8, 31),
    ],
)
def test_control_dates_follow_the_same_generic_rule(day):
    periods = report_periods(day)
    assert periods.day.start.date() == day - timedelta(days=1)
    assert periods.day.end.date() == day
    assert periods.previous_week.end == periods.week.start


def test_last_report_date_is_day_after_last_source_date():
    assert report_periods(date(2026, 8, 31)).day.start.date() == date(2026, 8, 30)
    with pytest.raises(ValueError):
        report_periods(date(2026, 9, 1))


def test_early_history_is_not_pretended_complete_or_silently_clipped():
    periods = report_periods(date(2025, 1, 7))
    assert not periods.has_full_comparison_history
    assert periods.previous_week.days == 7
    assert periods.previous_week.start.date() < date(2025, 1, 6)


@pytest.mark.parametrize("day", [date(2025, 1, 5), date(2025, 1, 6)])
def test_day_before_first_source_event_cannot_be_reported(day):
    with pytest.raises(ValueError):
        report_periods(day)


def test_naive_window_is_rejected():
    with pytest.raises(ValueError, match="UTC-aware"):
        DateWindow(datetime(2026, 1, 1), datetime(2026, 1, 2))


def test_non_utc_window_is_rejected():
    tz = timezone(timedelta(hours=3))
    with pytest.raises(ValueError, match="UTC-aware"):
        DateWindow(datetime(2026, 1, 1, tzinfo=tz), datetime(2026, 1, 2, tzinfo=tz))


def test_non_midnight_window_is_rejected():
    with pytest.raises(ValueError, match="midnight"):
        DateWindow(
            datetime(2026, 1, 1, 12, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
        )


def test_empty_window_is_rejected():
    boundary = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="precede"):
        DateWindow(boundary, boundary)
