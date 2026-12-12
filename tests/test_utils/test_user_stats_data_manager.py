"""Тесты менеджера статистики сообщений/голоса."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.models import DailyUserStats
from utils.time_utils import moscow_today
from utils.user_stats_data_manager import UserStatsDataManager, UserTotals


class _AwaitableRows:
    """Имитация Tortoise queryset: возвращает список строк при ``await``."""

    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def __await__(self):
        async def _coro() -> list[object]:
            return self._rows

        return _coro().__await__()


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
        await manager.add_voice_seconds(123, 300)
        row = await DailyUserStats.get(discord_user_id=123)
        assert (row.messages, row.voice_seconds) == (0, 300)

    async def test_add_voice_preserves_messages_and_other_days(self, manager, stats_db):
        day = date(2026, 7, 23)
        await manager.add_message(123, target_date=day)
        await manager.add_voice_seconds(123, 300, target_date=day)
        await manager.add_voice_seconds(123, 60, target_date=day)
        await manager.add_voice_seconds(123, 20, target_date=date(2026, 7, 24))
        row = await DailyUserStats.get(discord_user_id=123, date="2026-07-23")
        assert (row.messages, row.voice_seconds) == (1, 360)
        assert await DailyUserStats.all().count() == 2

    @pytest.mark.parametrize("seconds", [0, -60])
    async def test_non_positive_delta(self, manager, stats_db, seconds):
        await manager.add_voice_seconds(123, seconds)
        assert await DailyUserStats.all().count() == 0

    async def test_database_error_is_not_silenced(self, manager, stats_db):
        with (
            patch.object(stats_db, "execute_query", side_effect=RuntimeError("db unavailable")),
            pytest.raises(RuntimeError, match="db unavailable"),
        ):
            await manager.add_voice_seconds(123, 300)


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


class TestMonthlyTotals:
    """Сводка профиля исключает пустые строки и сохраняет оба вида активности."""

    async def test_monthly_totals(self, manager):
        rows = [
            SimpleNamespace(discord_user_id=1, messages=10, voice_seconds=120),
            SimpleNamespace(discord_user_id=2, messages=0, voice_seconds=80),
            SimpleNamespace(discord_user_id=3, messages=0, voice_seconds=0),
        ]
        with patch(
            "utils.user_stats_data_manager.MonthlyUserStats.filter",
            return_value=_AwaitableRows(rows),
        ) as query:
            totals = await manager.get_monthly_totals(2026, 5)
        query.assert_called_once_with(year=2026, month=5)
        assert totals == {1: UserTotals(1, 10, 120), 2: UserTotals(2, 0, 80)}

    async def test_no_data_returns_empty_mapping(self, manager):
        with patch(
            "utils.user_stats_data_manager.MonthlyUserStats.filter",
            return_value=_AwaitableRows([]),
        ):
            assert await manager.get_monthly_totals(2026, 5) == {}


class TestAllTimeTotals:
    """Тесты полного периода профиля."""

    @pytest.mark.asyncio
    async def test_merges_monthly_and_untransferred_daily_rows(self, manager):
        monthly_query = MagicMock()
        monthly_query.group_by.return_value.annotate.return_value.values.return_value = (
            _AwaitableRows(
                [
                    {
                        "discord_user_id": 1,
                        "total_messages": 10,
                        "total_voice": 100,
                    }
                ]
            )
        )
        daily_query = MagicMock()
        daily_query.group_by.return_value.annotate.return_value.values.return_value = (
            _AwaitableRows(
                [
                    {
                        "discord_user_id": 1,
                        "total_messages": 5,
                        "total_voice": 50,
                    },
                    {
                        "discord_user_id": 2,
                        "total_messages": 2,
                        "total_voice": 0,
                    },
                ]
            )
        )

        with (
            patch(
                "utils.user_stats_data_manager.MonthlyUserStats.all",
                return_value=monthly_query,
            ),
            patch(
                "utils.user_stats_data_manager.DailyUserStats.all",
                return_value=daily_query,
            ),
        ):
            totals = await manager.get_all_time_totals()

        assert totals == {
            1: UserTotals(1, 15, 150),
            2: UserTotals(2, 2, 0),
        }
