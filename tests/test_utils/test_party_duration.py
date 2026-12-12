"""Проверка календарной даты и времени начала /party."""

from datetime import UTC, datetime, timedelta

import pytest

from utils.party import parse_start_time
from utils.time_utils import MOSCOW_TZ


def test_start_time_is_moscow_and_remains_an_absolute_instant():
    now = datetime(2026, 10, 29, 17, tzinfo=UTC)
    start = parse_start_time("2026-10-30", "21:30", now=now)
    assert start == datetime(2026, 10, 30, 18, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "day,clock",
    [
        ("2026-10-29", "19:00"),
        ("2026-10-29", "24:00"),
        ("2026-10-29", "через 30"),
        ("2026-11-10", "21:00"),
        ("2026-02-30", "21:00"),
    ],
)
def test_invalid_or_past_start_is_not_silently_shifted(day, clock):
    with pytest.raises(ValueError):
        parse_start_time(day, clock, now=datetime(2026, 10, 29, 17, tzinfo=UTC))


def test_new_year_and_timezone_boundary():
    assert parse_start_time(
        "2027-01-01", "00:10", now=datetime(2026, 12, 31, 20, tzinfo=UTC)
    ) == datetime(2026, 12, 31, 21, 10, tzinfo=UTC)


@pytest.mark.parametrize("minutes", [1, 15, 240])
def test_start_time_includes_allowed_boundaries(minutes: int) -> None:
    now = datetime(2026, 10, 29, 17, tzinfo=UTC)
    start = now + timedelta(minutes=minutes)
    local = start.astimezone(MOSCOW_TZ)
    assert (
        parse_start_time(
            local.date().isoformat(),
            local.strftime("%H:%M"),
            now=now,
            min_minutes=1,
            max_minutes=240,
        )
        == start
    )


@pytest.mark.parametrize("clock", ["20:01", "20:16"])
def test_start_time_respects_custom_limits(clock: str) -> None:
    now = datetime(2026, 10, 29, 17, tzinfo=UTC)
    with pytest.raises(ValueError):
        parse_start_time("2026-10-29", clock, now=now, min_minutes=2, max_minutes=15)


def test_start_time_requires_aware_now() -> None:
    with pytest.raises(ValueError, match="часовой пояс"):
        parse_start_time("2026-10-29", "21:30", now=datetime(2026, 10, 29, 17))
