"""Тесты календарного разбиения временных интервалов."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest

from utils.time_utils import (
    MOSCOW_TZ,
    moscow_today,
    session_checkpoint,
    split_interval_by_local_date,
)


def test_moscow_today_uses_moscow_calendar_date() -> None:
    """Дата берётся в МСК, а не из часового пояса хоста."""
    with patch("utils.time_utils.datetime") as mock_datetime:
        mock_datetime.now.return_value = datetime(2026, 8, 21, 0, 30, tzinfo=MOSCOW_TZ)

        assert moscow_today() == date(2026, 8, 21)
        mock_datetime.now.assert_called_once_with(MOSCOW_TZ)


def test_split_interval_inside_one_moscow_day() -> None:
    """Интервал без полуночи остаётся одной частью."""
    started_at = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)
    ended_at = datetime(2026, 7, 24, 10, 5, tzinfo=UTC)

    assert split_interval_by_local_date(started_at, ended_at) == [(date(2026, 7, 24), 300)]


def test_split_interval_at_moscow_midnight() -> None:
    """Секунды до и после московской полуночи попадают в разные даты."""
    started_at = datetime(2026, 7, 23, 20, 59, 58, tzinfo=UTC)
    ended_at = datetime(2026, 7, 23, 21, 0, 3, tzinfo=UTC)

    assert split_interval_by_local_date(started_at, ended_at) == [
        (date(2026, 7, 23), 2),
        (date(2026, 7, 24), 3),
    ]


def test_split_interval_preserves_total_with_microseconds() -> None:
    """Округление около полуночи не меняет полную длительность."""
    started_at = datetime(2026, 7, 23, 20, 59, 59, 800_000, tzinfo=UTC)
    ended_at = datetime(2026, 7, 23, 21, 0, 1, 100_000, tzinfo=UTC)

    parts = split_interval_by_local_date(started_at, ended_at)

    assert parts == [(date(2026, 7, 24), 1)]
    assert sum(seconds for _, seconds in parts) == 1


def test_split_interval_rejects_naive_datetime() -> None:
    """Naive datetime не должен молча интерпретироваться в локальном поясе."""
    with pytest.raises(ValueError, match="часовой пояс"):
        split_interval_by_local_date(
            datetime(2026, 7, 24, 10, 0),
            datetime(2026, 7, 24, 10, 1),
        )


@pytest.mark.parametrize(
    ("seconds", "qualified", "credited"),
    [
        (-0.1, False, None),
        (0.9, True, 0),
        (59.99, False, 0),
        (60, False, 60),
        (3.99, True, 3),
        (99.999, False, 99),
        (100, True, None),
    ],
)
def test_session_checkpoint_bounds(seconds: float, qualified: bool, credited: int | None) -> None:
    start = datetime(2026, 12, 31, 20, 59, tzinfo=UTC)
    result = session_checkpoint(
        start, start + timedelta(seconds=seconds), minimum=60, maximum=100, qualified=qualified
    )
    assert result == (None if credited is None else start + timedelta(seconds=credited))


def test_fractional_seconds_survive_repeated_saves_across_new_year() -> None:
    start = datetime(2026, 12, 31, 20, 58, 59, 800000, tzinfo=UTC)
    cursor = start
    parts: list[tuple[date, int]] = []
    for seconds in (30.4, 60.1, 60.9, 61.8, 63.2):
        end = session_checkpoint(
            cursor,
            start + timedelta(seconds=seconds),
            minimum=60,
            maximum=300,
            qualified=bool(parts),
        )
        assert end is not None
        parts.extend(split_interval_by_local_date(cursor, end))
        cursor = end
    assert cursor == start + timedelta(seconds=63)
    assert sum(value for day, value in parts if day == date(2026, 12, 31)) == 60
    assert sum(value for day, value in parts if day == date(2027, 1, 1)) == 3
