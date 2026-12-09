"""Tests of keeping the statistic rows that hold one hour."""

from datetime import UTC, date, datetime, timedelta

from custom_components.electricity_contracts.const import FRANCE_TIME_ZONE
from custom_components.electricity_contracts.costing import hourly_rows, last_rows_daily

HOUR = timedelta(hours=1)


def midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=FRANCE_TIME_ZONE).astimezone(
        UTC
    )


def daily(first: date, days: int) -> list[tuple[datetime, float]]:
    return [(midnight(first + timedelta(days=n)), 24.0) for n in range(days)]


def hourly(start: datetime, hours: int) -> list[tuple[datetime, float]]:
    return [(start + HOUR * n, 0.5) for n in range(hours)]


def kept(rows: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    return [(hour.start, hour.kwh) for hour in hourly_rows(rows)]


def test_hourly_rows_are_kept() -> None:
    rows = hourly(datetime(2026, 4, 1, tzinfo=UTC), 5)
    assert kept(rows) == rows


def test_daily_rows_are_not_costed() -> None:
    assert kept(daily(date(2025, 4, 1), 3)) == []
    # Across the spring change the day has 23 hours.
    assert kept(daily(date(2026, 3, 28), 3)) == []


def test_switch_from_daily_to_hourly_rows() -> None:
    # Like a Linky meter whose load curve starts on 22 March 2026.
    hours = hourly(midnight(date(2026, 3, 22)), 30)
    assert kept(daily(date(2026, 3, 19), 3) + hours) == hours


def test_single_midnight_row_is_an_hour() -> None:
    rows = [(midnight(date(2025, 4, 1)), 0.5)]
    assert kept(rows) == rows


def test_missing_hours_are_not_estimated() -> None:
    start = datetime(2026, 10, 25, tzinfo=UTC)
    rows = [(start, 0.4), (start + 2 * HOUR, 0.8)]
    assert kept(rows) == rows


def test_daily_rows_around_a_missing_day_are_not_costed() -> None:
    # The Linky gave nothing for 3 April 2025: neither the day before nor the
    # last day is an hour at midnight.
    rows = daily(date(2025, 4, 1), 2) + daily(date(2025, 4, 4), 2)
    assert kept(rows) == []


def test_last_daily_row_after_a_missing_day_is_not_costed() -> None:
    rows = daily(date(2025, 4, 1), 2) + daily(date(2025, 4, 4), 1)
    assert kept(rows) == []


def newest_first(rows: list[tuple[datetime, float]]) -> list[float]:
    """Give the starts of the last two rows, as get_last_statistics does."""
    return [start.timestamp() for start, _ in reversed(rows[-2:])]


def test_last_rows_tell_a_daily_statistic() -> None:
    assert last_rows_daily(newest_first(daily(date(2025, 4, 1), 3)))
    assert not last_rows_daily(
        newest_first(hourly(datetime(2026, 4, 1, tzinfo=UTC), 3))
    )
    # One row tells nothing.
    assert not last_rows_daily(newest_first(daily(date(2025, 4, 1), 1)))


def test_hours_a_day_apart_are_not_daily() -> None:
    # The Linky gave no hour for a day: the costing keeps both hours, so the
    # statistic isn't daily either.
    start = datetime(2026, 4, 1, 10, tzinfo=UTC)
    rows = [(start, 0.5), (start + 30 * HOUR, 0.5)]
    assert kept(rows) == rows
    assert not last_rows_daily(newest_first(rows))
