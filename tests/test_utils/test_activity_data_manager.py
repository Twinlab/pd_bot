"""Тесты для модуля управления данными активности пользователей."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils.activity_data_manager import ActivityDataManager
from utils.models import DailyActivity, MonthlyActivity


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


class TestAddGameIntervals:
    """Атомарная запись игрового времени на настоящей SQLite."""

    async def test_create_and_increment(self, manager, stats_db):
        game = "Tom Clancy's Rainbow Six Siege"
        day = date(2026, 12, 31)
        await manager.add_game_intervals({(123, game, day): 3600})
        await manager.add_game_intervals({(123, game, day): 30})
        row = await DailyActivity.get(discord_user_id=123, game_name=game)
        assert row.date == day.isoformat()
        assert row.seconds_played_today == 3630

    async def test_separate_by_player_game_and_day(self, manager, stats_db):
        day = date(2026, 12, 31)
        await manager.add_game_intervals(
            {
                (123, "Dota 2", day): 60,
                (123, "CS2", day): 30,
                (456, "Dota 2", day): 15,
                (123, "Dota 2", date(2027, 1, 1)): 20,
            }
        )
        assert await manager.get_daily_stats(day) == {
            123: {"Dota 2": 60, "CS2": 30},
            456: {"Dota 2": 15},
        }
        assert await manager.get_daily_stats(date(2027, 1, 1)) == {123: {"Dota 2": 20}}

    @pytest.mark.parametrize("seconds", [0, -100])
    async def test_non_positive_seconds(self, manager, seconds, stats_db):
        await manager.add_game_intervals({(123, "Dota 2", date(2026, 8, 1)): seconds})
        assert await DailyActivity.all().count() == 0

    async def test_database_error_propagates(self, manager, stats_db):
        with (
            patch.object(stats_db, "execute_query", side_effect=RuntimeError("db unavailable")),
            pytest.raises(RuntimeError, match="db unavailable"),
        ):
            await manager.add_game_intervals({(123, "Dota 2", date(2026, 8, 1)): 3600})

    async def test_concurrent_increments(self, manager, stats_db):
        intervals = {(123, "Dota 2", date(2026, 8, 1)): 60}
        await asyncio.gather(*(manager.add_game_intervals(intervals) for _ in range(10)))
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


class TestProfileGames:
    """Сводка игр одного участника на реальных таблицах SQLite."""

    @pytest.mark.parametrize(
        ("year", "month", "expected"),
        [(2026, 5, 360), (2026, None, 480), (None, None, 590)],
    )
    async def test_profile_periods(self, manager, stats_db, year, month, expected):
        for y, m, seconds in [(2026, 5, 300), (2026, 4, 100), (2025, 5, 80)]:
            await MonthlyActivity.create(
                discord_user_id=1, year=y, month=m, game_name="A", total_seconds_in_month=seconds
            )
        await MonthlyActivity.create(
            discord_user_id=2, year=2026, month=5, game_name="A", total_seconds_in_month=1000
        )
        await MonthlyActivity.create(
            discord_user_id=1, year=2026, month=5, game_name="B", total_seconds_in_month=240
        )
        for day, seconds in [
            ("2026-05-01", 20),
            ("2026-05-02", 40),
            ("2026-04-03", 20),
            ("2025-05-01", 30),
        ]:
            await DailyActivity.create(
                discord_user_id=1, date=day, game_name="A", seconds_played_today=seconds
            )
        await DailyActivity.create(
            discord_user_id=1, date="2026-05-01", game_name="C", seconds_played_today=80
        )
        await DailyActivity.create(
            discord_user_id=2, date="2026-05-01", game_name="C", seconds_played_today=90
        )
        await DailyActivity.create(discord_user_id=1, date="2026-05-01", game_name="D")
        assert await manager.get_profile_games(1, year=year, month=month) == {
            "A": expected,
            "B": 240,
            "C": 80,
        }
        assert await manager.get_profile_games(3, year=year, month=month) == {}

    async def test_month_requires_year(self, manager, stats_db):
        with pytest.raises(ValueError):
            await manager.get_profile_games(42, month=5)

    @pytest.mark.parametrize("failed", ["monthly_activity", "daily_activity"])
    async def test_profile_partial_read(self, manager, stats_db, failed):
        await MonthlyActivity.create(
            discord_user_id=1, year=2026, month=5, game_name="A", total_seconds_in_month=240
        )
        await DailyActivity.create(
            discord_user_id=1, date="2026-05-01", game_name="B", seconds_played_today=120
        )
        query = stats_db.execute_query

        async def fail_one_table(sql, params):
            if failed in sql:
                raise RuntimeError("db")
            return await query(sql, params)

        with patch.object(stats_db, "execute_query", side_effect=fail_one_table):
            expected = {"B": 120} if failed == "monthly_activity" else {"A": 240}
            assert await manager.get_profile_games(1, year=2026, month=5) == expected
            assert await manager.get_profile_games(1, year=2026) == expected
            assert await manager.get_profile_games(1) == {}


async def test_profile_reads_original_sqlite_schema_without_id(manager, stats_db):
    # На ранних установках игровые таблицы имеют составной первичный ключ.
    await stats_db.execute_script(
        '''
        CREATE TEMP TABLE monthly_activity (
            discord_user_id INTEGER, game_name TEXT, year INTEGER, month INTEGER,
            total_seconds_in_month INTEGER,
            PRIMARY KEY (discord_user_id, game_name, year, month)
        );
        CREATE TEMP TABLE daily_activity (
            discord_user_id INTEGER, game_name TEXT, date TEXT, seconds_played_today INTEGER,
            PRIMARY KEY (discord_user_id, game_name, date)
        );
        INSERT INTO monthly_activity VALUES (1, 'Z', 2026, 12, 100), (1, 'A', 2026, 12, 150);
        INSERT INTO daily_activity VALUES (1, 'Z', '2026-12-13', 50);
        '''
    )
    games = await manager.get_profile_games(1, year=2026, month=12)
    assert list(games.items()) == [("Z", 150), ("A", 150)]
    assert await manager.get_profile_games(1) == games
