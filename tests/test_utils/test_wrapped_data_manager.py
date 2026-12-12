"""Снимок wrapped проверяется на SQLite, включая перенос дневных записей."""

from collections.abc import AsyncIterator
from datetime import date, datetime
from unittest.mock import patch

import pytest
from tortoise import Tortoise

from utils.activity_data_manager import ActivityDataManager
from utils.models import (
    DailyActivity,
    DailyUserStats,
    MonthlyActivity,
    MonthlyUserStats,
    ReactedMessage,
    TyanRoll,
)
from utils.top_reactions_data_manager import TopReactionsDataManager
from utils.user_stats_data_manager import UserStatsDataManager
from utils.wrapped.builder import build_personal_wrapped
from utils.wrapped_data_manager import WrappedDataManager


@pytest.fixture
async def db() -> AsyncIterator[None]:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["utils.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def test_monthly_and_daily_snapshot_stays_same_after_transfer(db) -> None:
    await MonthlyUserStats.create(discord_user_id=1, year=2026, month=8,
                                  messages=100, voice_seconds=3600)
    await DailyUserStats.create(discord_user_id=1, date="2026-08-31",
                                messages=20, voice_seconds=60)
    await MonthlyActivity.create(discord_user_id=1, game_name="A", year=2026,
                                 month=8, total_seconds_in_month=1800)
    await DailyActivity.create(discord_user_id=1, game_name="A", date="2026-08-31",
                               seconds_played_today=1801)
    await DailyActivity.create(discord_user_id=9, game_name="B", date="2026-09-01",
                               seconds_played_today=9000)
    manager = WrappedDataManager()
    before = await manager.get_month(2026, 8)
    assert before.active_months == {1: 1}
    assert before.users[1].messages == 120
    assert before.users[1].voice_seconds == 3660
    assert before.games == {1: {"A": 3601}}
    assert await UserStatsDataManager().transfer_daily_to_monthly(date(2026, 8, 31))
    assert await ActivityDataManager().transfer_daily_to_monthly(date(2026, 8, 31))
    assert await manager.get_month(2026, 8) == before


async def test_empty_month_is_successful_empty_snapshot(db) -> None:
    snapshot = await WrappedDataManager().get_month(2026, 1)
    assert snapshot.users == snapshot.games == {}


async def test_read_error_propagates(db) -> None:
    with patch("utils.wrapped_data_manager.DailyUserStats.filter",
               side_effect=RuntimeError("read failed")):
        with pytest.raises(RuntimeError, match="read failed"):
            await WrappedDataManager().get_month(2026, 8)


async def test_negative_counter_rejected(db) -> None:
    await MonthlyUserStats.create(discord_user_id=1, year=2026, month=8,
                                  messages=-1, voice_seconds=0)
    with pytest.raises(ValueError):
        await WrappedDataManager().get_month(2026, 8)


async def test_invalid_period_rejected() -> None:
    with pytest.raises(ValueError):
        await WrappedDataManager().get_month(2026, 13)


async def test_year_snapshot_merges_months_and_pending_days(db) -> None:
    for month in (1,2):
        await MonthlyUserStats.create(discord_user_id=1, year=2026, month=month,
                                      messages=100, voice_seconds=3600)
        await MonthlyActivity.create(discord_user_id=1, game_name="A", year=2026,
                                     month=month,total_seconds_in_month=1800)
    await DailyUserStats.create(discord_user_id=1, date="2026-12-31",messages=10,voice_seconds=1)
    await DailyActivity.create(discord_user_id=1, game_name="A",date="2026-12-31",
                               seconds_played_today=1)
    await DailyUserStats.create(discord_user_id=1,date="2025-12-31",messages=999,voice_seconds=9)
    result=await WrappedDataManager().get_year(2026)
    assert result.users[1].messages == 210
    assert result.users[1].voice_seconds == 7201
    assert result.games == {1:{"A":3601}}
    assert result.user_months == result.game_months == frozenset({1,2,12})


async def test_year_read_errors_and_invalid_year_propagate(db) -> None:
    with patch("utils.wrapped_data_manager.DailyUserStats.filter",side_effect=RuntimeError("read")):
        with pytest.raises(RuntimeError):
            await WrappedDataManager().get_year(2026)
    with pytest.raises(ValueError):
        await WrappedDataManager().get_year(0)


async def test_personal_new_year_cutoff_is_moscow_midnight(db) -> None:
    for day, value in [("2026-12-31", 7), ("2027-01-01", 100)]:
        await DailyUserStats.create(
            discord_user_id=1, date=day, messages=value, voice_seconds=value * 60
        )
        await DailyActivity.create(
            discord_user_id=1, game_name="Dota 2", date=day, seconds_played_today=value * 120
        )
    for message_id, (posted_at, count) in enumerate(
        [
            (datetime(2025, 12, 31, 20, 59, 59), 32),
            (datetime(2025, 12, 31, 21), 2),
            (datetime(2026, 12, 31, 20, 59, 59), 3),
            (datetime(2026, 12, 31, 21), 16),
        ],
        start=1,
    ):
        await ReactedMessage.create(
            message_id=message_id, channel_id=1, author_id=1, content="", jump_url="",
            posted_at=posted_at, historical_reaction_count=count,
        )
    with (
        patch("utils.time_utils.moscow_today", return_value=date(2027, 1, 1)),
        patch("utils.wrapped.monthly.moscow_today", return_value=date(2027, 1, 1)),
    ):
        card = await build_personal_wrapped(
            user_id=1, year=2026, reactions_mgr=TopReactionsDataManager(), data_since="2026-06-01"
        )
    assert card.period_label == "2026 год"
    assert (card.messages, card.voice_seconds, card.game_seconds) == (7, 420, 840)
    assert card.reactions_received == 5
    assert card.previous == {}


async def test_active_months_count_each_month_once_per_member(db) -> None:
    await MonthlyUserStats.create(discord_user_id=1, year=2026, month=1, messages=1)
    await MonthlyUserStats.create(discord_user_id=1, year=2026, month=2)
    await MonthlyUserStats.create(discord_user_id=2, year=2026, month=1, voice_seconds=60)
    await DailyUserStats.create(discord_user_id=1, date="2026-01-30", voice_seconds=120)
    await DailyUserStats.create(discord_user_id=1, date="2026-01-31", messages=2)
    await DailyUserStats.create(discord_user_id=1, date="2026-12-31", voice_seconds=60)
    await DailyUserStats.create(discord_user_id=2, date="2027-01-01", messages=10)
    await DailyActivity.create(
        discord_user_id=3, game_name="A", date="2026-03-01", seconds_played_today=900
    )

    snapshot = await WrappedDataManager().get_year(2026)
    assert snapshot.active_months == {1: 2, 2: 1}
    assert snapshot.user_months == frozenset({1, 2, 12})
    assert snapshot.game_months == frozenset({3})


async def test_tyan_days_use_roll_dates_and_count_each_user_separately(db) -> None:
    for uid, day in (
        (1, date(2025, 12, 31)),
        (1, date(2026, 1, 1)),
        (1, date(2026, 1, 1)),
        (1, date(2026, 12, 31)),
        (2, date(2026, 12, 31)),
        (2, date(2027, 1, 1)),
    ):
        await TyanRoll.get_or_create(
            discord_user_id=uid,
            date=day,
            defaults={"kind": "normal", "text": "test", "created_at": datetime(2026, 1, 1)},
        )

    manager = WrappedDataManager()
    assert await manager.get_tyan_days(2026) == {1: 2, 2: 1}
    assert await manager.get_tyan_days(2024) == {}


async def test_tyan_days_error_does_not_affect_year_snapshot(db) -> None:
    manager = WrappedDataManager()
    with patch.object(TyanRoll, "filter", side_effect=RuntimeError("read failed")):
        assert (await manager.get_year(2026)).active_months == {}
        with pytest.raises(RuntimeError, match="read failed"):
            await manager.get_tyan_days(2026)
