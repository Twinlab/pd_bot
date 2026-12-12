"""Тесты для модуля управления данными активности пользователей."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.activity_data_manager import ActivityDataManager
from utils.models import DailyActivity
from utils.time_utils import moscow_today


@pytest.fixture
def manager():
    """Создает экземпляр ActivityDataManager."""
    return ActivityDataManager()


class TestActivityDataManagerInit:
    """Тесты инициализации ActivityDataManager."""

    def test_init(self):
        """Тест инициализации."""
        manager = ActivityDataManager()
        assert manager is not None


class TestUpdateActivity:
    """Атомарная запись игрового времени на настоящей SQLite."""

    async def test_create_and_increment(self, manager, stats_db):
        game = "Tom Clancy's Rainbow Six Siege"
        await manager.update_activity(123, game, 3600)
        await manager.update_activity(123, game, 30)
        row = await DailyActivity.get(discord_user_id=123, game_name=game)
        assert row.date == moscow_today().isoformat()
        assert row.seconds_played_today == 3630

    async def test_separate_by_player_game_and_day(self, manager, stats_db):
        day = date(2026, 12, 31)
        await manager.update_activity(123, "Dota 2", 60, target_date=day)
        await manager.update_activity(123, "CS2", 30, target_date=day)
        await manager.update_activity(456, "Dota 2", 15, target_date=day)
        await manager.update_activity(123, "Dota 2", 20, target_date=date(2027, 1, 1))
        assert await manager.get_daily_stats(day) == {
            123: {"Dota 2": 60, "CS2": 30},
            456: {"Dota 2": 15},
        }
        assert await manager.get_daily_stats(date(2027, 1, 1)) == {123: {"Dota 2": 20}}

    @pytest.mark.parametrize("seconds", [0, -100])
    async def test_non_positive_seconds(self, manager, seconds, stats_db):
        await manager.update_activity(123, "Dota 2", seconds)
        assert await DailyActivity.all().count() == 0

    async def test_database_error_propagates(self, manager, stats_db):
        with (
            patch.object(stats_db, "execute_query", side_effect=RuntimeError("db unavailable")),
            pytest.raises(RuntimeError, match="db unavailable"),
        ):
            await manager.update_activity(123, "Dota 2", 3600)

    async def test_concurrent_increments(self, manager, stats_db):
        await asyncio.gather(*(manager.update_activity(123, "Dota 2", 60) for _ in range(10)))
        assert (await DailyActivity.get(discord_user_id=123)).seconds_played_today == 600


class TestGetDailyStats:
    """Тесты метода get_daily_stats."""

    @pytest.mark.asyncio
    async def test_get_daily_stats_success(self, manager):
        """Тест успешного получения дневной статистики."""
        mock_activity1 = MagicMock(
            discord_user_id=123, game_name="Dota 2", seconds_played_today=3600
        )
        mock_activity2 = MagicMock(
            discord_user_id=123, game_name="CS:GO", seconds_played_today=1800
        )
        mock_activity3 = MagicMock(
            discord_user_id=456, game_name="Dota 2", seconds_played_today=7200
        )

        with patch("utils.activity_data_manager.DailyActivity.filter") as mock_filter:
            # Имитируем awaitable результат filter()
            future = asyncio.Future()
            future.set_result([mock_activity1, mock_activity2, mock_activity3])
            mock_filter.return_value = future

            target_date = date(2024, 5, 26)
            result = await manager.get_daily_stats(target_date)

            expected = {123: {"Dota 2": 3600, "CS:GO": 1800}, 456: {"Dota 2": 7200}}
            assert result == expected

    @pytest.mark.asyncio
    async def test_get_daily_stats_empty_result(self, manager):
        """Тест получения дневной статистики без данных."""
        with patch("utils.activity_data_manager.DailyActivity.filter") as mock_filter:
            future = asyncio.Future()
            future.set_result([])
            mock_filter.return_value = future

            target_date = date(2024, 5, 26)
            result = await manager.get_daily_stats(target_date)

            assert result == {}

    @pytest.mark.asyncio
    async def test_get_daily_stats_database_error(self, manager):
        """Тест обработки ошибки базы данных при получении дневной статистики."""
        with patch(
            "utils.activity_data_manager.DailyActivity.filter",
            side_effect=Exception("Database error"),
        ):
            target_date = date(2024, 5, 26)
            result = await manager.get_daily_stats(target_date)
            assert result == {}


async def test_daily_strict_read_propagates_database_error(manager):
    with patch("utils.activity_data_manager.DailyActivity.filter", side_effect=RuntimeError("db")):
        with pytest.raises(RuntimeError, match="db"):
            await manager.get_daily_stats(date(2026, 10, 29), strict=True)


@pytest.mark.parametrize("include_pending", [False, True])
async def test_monthly_strict_read_propagates_database_error(manager, include_pending):
    with (
        patch("utils.activity_data_manager.MonthlyActivity.filter", side_effect=RuntimeError("db")),
        patch(
            "utils.wrapped_data_manager.WrappedDataManager.get_month",
            new=AsyncMock(side_effect=RuntimeError("db")),
        ),
    ):
        with pytest.raises(RuntimeError, match="db"):
            await manager.get_aggregated_monthly_stats(
                2026, 10, strict=True, include_pending=include_pending
            )


async def test_monthly_includes_pending_from_consistent_snapshot(manager):
    snapshot = MagicMock(games={123: {"Dota 2": 7200}})
    with patch(
        "utils.wrapped_data_manager.WrappedDataManager.get_month",
        new=AsyncMock(return_value=snapshot),
    ) as read:
        result = await manager.get_aggregated_monthly_stats(
            2026, 10, strict=True, include_pending=True
        )
    assert result == {123: {"Dota 2": 7200}}
    read.assert_awaited_once_with(2026, 10)


class TestGetPendingDailyDates:
    """Тесты получения неархивированных дат."""

    @pytest.mark.asyncio
    async def test_returns_sorted_unique_dates(self, manager):
        """Возвращает старые даты в хронологическом порядке без дублей."""
        queryset = MagicMock()
        queryset.distinct.return_value.values_list = AsyncMock(
            return_value=["2025-05-01", "2025-04-29", "2025-05-01"]
        )

        with patch(
            "utils.activity_data_manager.DailyActivity.filter",
            return_value=queryset,
        ) as mock_filter:
            result = await manager.get_pending_daily_dates(date(2025, 5, 2))

        assert result == [date(2025, 4, 29), date(2025, 5, 1)]
        mock_filter.assert_called_once_with(date__lt="2025-05-02")
        queryset.distinct.assert_called_once_with()
        queryset.distinct.return_value.values_list.assert_awaited_once_with("date", flat=True)

    @pytest.mark.asyncio
    async def test_skips_invalid_dates(self, manager):
        """Повреждённая дата не блокирует архивацию корректных записей."""
        queryset = MagicMock()
        queryset.distinct.return_value.values_list = AsyncMock(
            return_value=["not-a-date", "2025-05-01"]
        )

        with patch(
            "utils.activity_data_manager.DailyActivity.filter",
            return_value=queryset,
        ):
            result = await manager.get_pending_daily_dates(date(2025, 5, 2))

        assert result == [date(2025, 5, 1)]

    @pytest.mark.asyncio
    async def test_database_error_returns_empty_list(self, manager):
        """Ошибка чтения не мешает обработать как минимум вчерашний день."""
        with patch(
            "utils.activity_data_manager.DailyActivity.filter",
            side_effect=Exception("Database error"),
        ):
            result = await manager.get_pending_daily_dates(date(2025, 5, 2))

        assert result == []


class TestTransferDailyToMonthly:
    """Тесты метода transfer_daily_to_monthly."""

    @pytest.mark.asyncio
    async def test_transfer_daily_to_monthly_success(self, manager):
        """Тест успешного переноса дневных данных в месячные (создание новой записи)."""
        mock_daily_record = MagicMock(
            discord_user_id=123, game_name="Dota 2", seconds_played_today=3600
        )

        # Мокаем транзакцию
        mock_transaction = AsyncMock()
        mock_transaction.__aenter__ = AsyncMock()
        mock_transaction.__aexit__ = AsyncMock()

        with patch("tortoise.transactions.in_transaction", return_value=mock_transaction):
            with patch("utils.activity_data_manager.DailyActivity.filter") as mock_daily_filter:
                mock_daily_queryset = MagicMock()
                mock_daily_queryset.all = AsyncMock(return_value=[mock_daily_record])
                mock_daily_queryset.delete = AsyncMock()
                mock_daily_filter.return_value = mock_daily_queryset

                with (
                    patch(
                        "utils.activity_data_manager.MonthlyActivity.filter"
                    ) as mock_monthly_filter,
                    patch(
                        "utils.activity_data_manager.MonthlyActivity.bulk_create",
                        new_callable=AsyncMock,
                    ) as mock_bulk_create,
                ):
                    # Существующих записей нет — будет INSERT.
                    mock_monthly_filter.return_value.all = AsyncMock(return_value=[])
                    mock_monthly_filter.return_value.update = AsyncMock(return_value=0)

                    target_date = date(2024, 5, 26)
                    result = await manager.transfer_daily_to_monthly(target_date)

                    assert result is True
                    mock_bulk_create.assert_called_once()

    @pytest.mark.asyncio
    async def test_transfer_daily_to_monthly_update_existing(self, manager):
        """Тест обновления существующей месячной записи."""
        mock_daily_record = MagicMock(
            discord_user_id=123, game_name="Dota 2", seconds_played_today=3600
        )

        mock_transaction = AsyncMock()
        mock_transaction.__aenter__ = AsyncMock()
        mock_transaction.__aexit__ = AsyncMock()

        existing_monthly = MagicMock(discord_user_id=123, game_name="Dota 2")

        with patch("tortoise.transactions.in_transaction", return_value=mock_transaction):
            with patch("utils.activity_data_manager.DailyActivity.filter") as mock_daily_filter:
                mock_daily_queryset = MagicMock()
                mock_daily_queryset.all = AsyncMock(return_value=[mock_daily_record])
                mock_daily_queryset.delete = AsyncMock()
                mock_daily_filter.return_value = mock_daily_queryset

                with (
                    patch(
                        "utils.activity_data_manager.MonthlyActivity.filter"
                    ) as mock_monthly_filter,
                    patch(
                        "utils.activity_data_manager.MonthlyActivity.bulk_create",
                        new_callable=AsyncMock,
                    ) as mock_bulk_create,
                ):
                    # Существующая запись уже есть — будет UPDATE, не INSERT.
                    mock_monthly_filter.return_value.all = AsyncMock(
                        return_value=[existing_monthly]
                    )
                    mock_monthly_filter.return_value.update = AsyncMock(return_value=1)

                    target_date = date(2024, 5, 26)
                    result = await manager.transfer_daily_to_monthly(target_date)

                    assert result is True
                    mock_bulk_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_transfer_daily_to_monthly_error(self, manager):
        """Тест обработки ошибки при переносе."""
        with patch(
            "tortoise.transactions.in_transaction", side_effect=Exception("Transaction error")
        ):
            target_date = date(2024, 5, 26)
            result = await manager.transfer_daily_to_monthly(target_date)
            assert result is False


class TestGetMonthlyStats:
    """Тесты метода get_monthly_stats."""

    @pytest.mark.asyncio
    async def test_get_monthly_stats_success(self, manager):
        """Тест успешного получения месячной статистики."""
        mock_activity1 = MagicMock(game_name="Dota 2", total_seconds_in_month=36000)
        mock_activity2 = MagicMock(game_name="CS:GO", total_seconds_in_month=18000)

        with patch("utils.activity_data_manager.MonthlyActivity.filter") as mock_filter:
            future = asyncio.Future()
            future.set_result([mock_activity1, mock_activity2])
            mock_filter.return_value = future

            result = await manager.get_monthly_stats(123, 2024, 5)

            expected = {"Dota 2": 36000, "CS:GO": 18000}
            assert result == expected

    @pytest.mark.asyncio
    async def test_get_monthly_stats_database_error(self, manager):
        """Тест обработки ошибки базы данных."""
        with patch(
            "utils.activity_data_manager.MonthlyActivity.filter",
            side_effect=Exception("Database error"),
        ):
            result = await manager.get_monthly_stats(123, 2024, 5)
            assert result == {}


class TestGetAggregatedMonthlyStats:
    """Тесты метода get_aggregated_monthly_stats."""

    @pytest.mark.asyncio
    async def test_get_aggregated_monthly_stats_success(self, manager):
        """Тест успешного получения агрегированной месячной статистики."""
        mock_activity1 = MagicMock(
            discord_user_id=123, game_name="Dota 2", total_seconds_in_month=36000
        )
        mock_activity2 = MagicMock(
            discord_user_id=123, game_name="CS:GO", total_seconds_in_month=18000
        )
        mock_activity3 = MagicMock(
            discord_user_id=456, game_name="Dota 2", total_seconds_in_month=72000
        )

        with patch("utils.activity_data_manager.MonthlyActivity.filter") as mock_filter:
            future = asyncio.Future()
            future.set_result([mock_activity1, mock_activity2, mock_activity3])
            mock_filter.return_value = future

            result = await manager.get_aggregated_monthly_stats(2024, 5)

            expected = {123: {"Dota 2": 36000, "CS:GO": 18000}, 456: {"Dota 2": 72000}}
            assert result == expected

    @pytest.mark.asyncio
    async def test_get_aggregated_monthly_stats_database_error(self, manager):
        """Тест обработки ошибки базы данных."""
        with patch(
            "utils.activity_data_manager.MonthlyActivity.filter",
            side_effect=Exception("Database error"),
        ):
            result = await manager.get_aggregated_monthly_stats(2024, 5)
            assert result == {}


class TestGetAllTimeStats:
    """Тесты метода get_all_time_stats."""

    @pytest.mark.asyncio
    async def test_get_all_time_stats_success(self, manager):
        """Тест успешного получения статистики за все время."""
        # Мокаем месячные данные
        mock_monthly_data = [
            {"game_name": "Dota 2", "total_seconds": 360000},
            {"game_name": "CS:GO", "total_seconds": 180000},
        ]

        # Мокаем дневные данные
        mock_daily_activity1 = MagicMock(game_name="Dota 2", seconds_played_today=3600)
        mock_daily_activity2 = MagicMock(game_name="Valorant", seconds_played_today=1800)

        with patch("utils.activity_data_manager.MonthlyActivity.filter") as mock_monthly_filter:
            # Настройка цепочки вызовов для MonthlyActivity
            mock_group_by = MagicMock()
            mock_annotate = MagicMock()
            # В Tortoise: await Model.filter()...values() возвращает список
            # Но здесь мы мокаем результат await

            # Сложная цепочка моков для Tortoise ORM query builder
            # await MonthlyActivity.filter(...).group_by(...).annotate(...).values(...)

            # Проще замокать весь chain
            mock_values_future = asyncio.Future()
            mock_values_future.set_result(mock_monthly_data)

            mock_annotate.values.return_value = mock_values_future
            mock_group_by.annotate.return_value = mock_annotate
            mock_monthly_filter.return_value.group_by.return_value = mock_group_by

            with patch("utils.activity_data_manager.DailyActivity.filter") as mock_daily_filter:
                daily_future = asyncio.Future()
                daily_future.set_result([mock_daily_activity1, mock_daily_activity2])
                mock_daily_filter.return_value = daily_future

                result = await manager.get_all_time_stats(123)

                expected = {
                    "Dota 2": 363600,  # 360000 + 3600
                    "CS:GO": 180000,
                    "Valorant": 1800,
                }
                assert result == expected

    @pytest.mark.asyncio
    async def test_get_all_time_stats_database_error(self, manager):
        """Тест обработки ошибки базы данных."""
        with patch(
            "utils.activity_data_manager.MonthlyActivity.filter",
            side_effect=Exception("Database error"),
        ):
            result = await manager.get_all_time_stats(123)
            assert result == {}


class TestProfilePeriodQueries:
    """Тесты агрегатов, используемых интерактивным профилем."""

    @pytest.mark.asyncio
    async def test_get_daily_stats_by_prefix_sums_games(self, manager):
        rows = [
            MagicMock(game_name="Dota 2", seconds_played_today=120),
            MagicMock(game_name="Dota 2", seconds_played_today=180),
            MagicMock(game_name="CS2", seconds_played_today=60),
        ]
        with patch("utils.activity_data_manager.DailyActivity.filter") as mock_filter:
            future = asyncio.Future()
            future.set_result(rows)
            mock_filter.return_value = future

            result = await manager.get_daily_stats_by_prefix(123, "2026-07")

        assert result == {"Dota 2": 300, "CS2": 60}
        mock_filter.assert_called_once_with(
            discord_user_id=123,
            date__startswith="2026-07",
            seconds_played_today__gt=0,
        )

    @pytest.mark.asyncio
    async def test_get_yearly_stats_aggregates_months(self, manager):
        values = [
            {"game_name": "Dota 2", "total_seconds": 300},
            {"game_name": "CS2", "total_seconds": 60},
        ]
        with patch("utils.activity_data_manager.MonthlyActivity.filter") as mock_filter:
            future = asyncio.Future()
            future.set_result(values)
            mock_filter.return_value.group_by.return_value.annotate.return_value.values.return_value = future

            result = await manager.get_yearly_stats(123, 2026)

        assert result == {"Dota 2": 300, "CS2": 60}
        mock_filter.assert_called_once_with(
            discord_user_id=123,
            year=2026,
            total_seconds_in_month__gt=0,
        )
