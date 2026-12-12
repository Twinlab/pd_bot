"""Тесты менеджера статистики сообщений/голоса."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.models import DailyUserStats, MonthlyUserStats
from utils.time_utils import moscow_today
from utils.user_stats_data_manager import UserStatsDataManager, UserTotals


@pytest.fixture
def manager():
    return UserStatsDataManager()


class TestStaticHelpers:
    """Тесты чистых статических методов."""

    def test_merge_totals(self):
        a = {1: UserTotals(1, 10, 100), 2: UserTotals(2, 5, 0)}
        b = {1: UserTotals(1, 3, 50), 3: UserTotals(3, 0, 200)}
        merged = UserStatsDataManager.merge_totals(a, b)
        assert merged[1].messages == 13
        assert merged[1].voice_seconds == 150
        assert merged[2].messages == 5
        assert merged[3].voice_seconds == 200


class TestIncrement:
    """Атомарная запись сообщений и голоса на настоящей SQLite."""

    async def test_add_message_updates_existing(self, manager, stats_db):
        await manager.add_message(123)
        await manager.add_message(123)
        row = await DailyUserStats.get(discord_user_id=123)
        assert (row.date, row.messages, row.voice_seconds) == (moscow_today().isoformat(), 2, 0)

    async def test_message_can_arrive_after_its_moscow_day(self, manager, stats_db):
        await manager.add_message(123, target_date=date(2026, 12, 31))
        row = await DailyUserStats.get(discord_user_id=123, date="2026-12-31")
        assert row.messages == 1

    async def test_add_voice_creates_when_missing(self, manager, stats_db):
        await manager.add_voice_intervals({(123, date(2026, 7, 23)): 300})
        row = await DailyUserStats.get(discord_user_id=123)
        assert (row.messages, row.voice_seconds) == (0, 300)

    async def test_add_voice_preserves_messages_and_other_days(self, manager, stats_db):
        day = date(2026, 7, 23)
        await manager.add_message(123, target_date=day)
        await manager.add_voice_intervals({(123, day): 300})
        await manager.add_voice_intervals({(123, day): 60, (123, date(2026, 7, 24)): 20})
        row = await DailyUserStats.get(discord_user_id=123, date="2026-07-23")
        assert (row.messages, row.voice_seconds) == (1, 360)
        assert await DailyUserStats.all().count() == 2

    @pytest.mark.parametrize("seconds", [0, -60])
    async def test_non_positive_delta(self, manager, stats_db, seconds):
        await manager.add_voice_intervals({(123, date(2026, 7, 23)): seconds})
        assert await DailyUserStats.all().count() == 0

    async def test_database_error_is_not_silenced(self, manager, stats_db):
        with (
            patch.object(stats_db, "execute_query", side_effect=RuntimeError("db unavailable")),
            pytest.raises(RuntimeError, match="db unavailable"),
        ):
            await manager.add_voice_intervals({(123, date(2026, 7, 23)): 300})


class TestPendingDailyDates:
    """Тесты поиска дневных строк, оставшихся после простоя бота."""

    @pytest.mark.asyncio
    async def test_returns_sorted_unique_valid_dates(self, manager):
        query = MagicMock()
        query.distinct.return_value.values_list = AsyncMock(
            return_value=["2026-08-19", "invalid", "2026-08-17", "2026-08-19"]
        )

        with patch(
            "utils.user_stats_data_manager.DailyUserStats.filter", return_value=query
        ) as mock_filter:
            result = await manager.get_pending_daily_dates(date(2026, 8, 20))

        mock_filter.assert_called_once_with(date__lt="2026-08-20")
        assert result == [date(2026, 8, 17), date(2026, 8, 19)]

    @pytest.mark.asyncio
    async def test_database_error_returns_empty_list(self, manager):
        with patch(
            "utils.user_stats_data_manager.DailyUserStats.filter",
            side_effect=RuntimeError("db unavailable"),
        ):
            assert await manager.get_pending_daily_dates(date(2026, 8, 20)) == []


class TestProfileTotals:
    """Чтение личных счётчиков и рейтинга в одном периоде."""

    @pytest.mark.parametrize(
        ("year", "month", "messages", "voice"),
        [(2026, 5, 15, 150), (2026, None, 17, 290), (None, None, 19, 360)],
    )
    async def test_profile_periods(self, manager, stats_db, year, month, messages, voice):
        await MonthlyUserStats.create(
            discord_user_id=1, year=2026, month=5, messages=10, voice_seconds=100
        )
        await MonthlyUserStats.create(
            discord_user_id=1, year=2026, month=4, messages=2, voice_seconds=120
        )
        await MonthlyUserStats.create(discord_user_id=1, year=2025, month=5, messages=2)
        await MonthlyUserStats.create(discord_user_id=3, year=2026, month=5)
        await DailyUserStats.create(discord_user_id=1, date="2026-05-01", messages=5)
        await DailyUserStats.create(discord_user_id=1, date="2026-05-02", voice_seconds=50)
        await DailyUserStats.create(discord_user_id=1, date="2026-04-04", voice_seconds=20)
        await DailyUserStats.create(discord_user_id=1, date="2025-05-04", voice_seconds=70)
        await DailyUserStats.create(discord_user_id=2, date="2026-05-03", voice_seconds=80)
        await DailyUserStats.create(discord_user_id=4, date="2026-05-03")

        expected = UserTotals(1, messages, voice)
        assert await manager.get_profile_totals(year=year, month=month) == {
            1: expected,
            2: UserTotals(2, 0, 80),
        }
        assert await manager.get_profile_totals(year=year, month=month, user_id=1) == {
            1: expected,
        }
        assert await manager.get_profile_totals(year=year, month=month, user_id=3) == {}

    async def test_profile_totals_empty_and_missing_year(self, manager, stats_db):
        assert await manager.get_profile_totals(year=2026, month=5) == {}
        with pytest.raises(ValueError):
            await manager.get_profile_totals(month=5)

    @pytest.mark.parametrize("failed", ["monthly_user_stats", "daily_user_stats"])
    async def test_profile_partial_read(self, manager, stats_db, failed):
        await MonthlyUserStats.create(discord_user_id=1, year=2026, month=5, messages=2)
        await DailyUserStats.create(discord_user_id=1, date="2026-05-01", messages=3)
        query = stats_db.execute_query

        async def fail_one_table(sql, params):
            if failed in sql:
                raise RuntimeError("db")
            return await query(sql, params)

        with patch.object(stats_db, "execute_query", side_effect=fail_one_table):
            expected = 3 if failed == "monthly_user_stats" else 2
            assert await manager.get_profile_totals(year=2026) == {1: UserTotals(1, expected, 0)}
            assert await manager.get_profile_totals() == (
                {} if failed == "monthly_user_stats" else {1: UserTotals(1, 2, 0)}
            )
