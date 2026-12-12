"""Тесты для кога ActivityTracker."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from freezegun import freeze_time

from cogs.activity import ActivityTracker
from utils.activity_data_manager import ActivityDataManager


@pytest.fixture(autouse=True)
def no_background_delivery():
    with (
        patch("discord.ext.tasks.Loop.start"),
        patch("cogs.activity.run_automatic_daily_report", new=AsyncMock()),
        patch("cogs.activity.run_automatic_monthly_report", new=AsyncMock()),
    ):
        yield


class TestActivityTrackerInit:
    """Тесты для инициализации и выгрузки ActivityTracker."""

    def test_activity_tracker_init(self, mock_bot):
        """Тест инициализации кога."""
        activity_tracker = ActivityTracker(mock_bot)

        assert activity_tracker.bot == mock_bot
        assert isinstance(activity_tracker.data_manager, ActivityDataManager)
        assert isinstance(activity_tracker.current_activities, dict)
        assert activity_tracker.scan_scheduled is False

    def test_activity_tracker_init_tasks(self, mock_bot):
        """Тест запуска фоновых задач при инициализации."""
        activity_tracker = ActivityTracker(mock_bot)

        assert hasattr(activity_tracker, "periodic_save")
        assert hasattr(activity_tracker, "daily_report")
        assert hasattr(activity_tracker, "monthly_report")

    @pytest.mark.asyncio
    async def test_activity_tracker_cog_unload(self, mock_bot):
        """Тест выгрузки кога."""
        activity_tracker = ActivityTracker(mock_bot)

        with (
            patch.object(activity_tracker.daily_report, "cancel") as mock_daily_report,
            patch.object(activity_tracker.monthly_report, "cancel") as mock_monthly_report,
            patch.object(activity_tracker.periodic_save, "cancel") as mock_periodic_save,
            patch.object(activity_tracker, "update_current_activities") as mock_update,
        ):
            await activity_tracker.cog_unload()

            mock_daily_report.assert_called_once()
            mock_monthly_report.assert_called_once()
            mock_periodic_save.assert_called_once()

            mock_update.assert_called_once_with(final_save=True)


class TestFailedActivityWrites:
    @pytest.mark.parametrize("event", ["stop", "switch", "leave"])
    async def test_closed_session_is_not_extended_while_database_is_unavailable(
        self, mock_bot, event: str
    ):
        tracker = ActivityTracker(mock_bot)
        start = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)
        ended = start + timedelta(minutes=5)
        retried = start + timedelta(minutes=15)
        tracker.current_activities[123] = ("Dota 2", start)
        before = MagicMock(spec=discord.Member)
        before.id = 123
        before.bot = False
        before.activities = [discord.Game("Dota 2")]
        after = MagicMock(spec=discord.Member)
        after.id = 123
        after.bot = False
        after.activities = [discord.Game("Counter-Strike 2")] if event == "switch" else []

        with (
            patch("cogs.activity.datetime") as clock,
            patch("cogs.activity.is_application", return_value=False),
            patch.object(
                tracker.data_manager,
                "update_activity",
                new=AsyncMock(side_effect=[RuntimeError("Database unavailable"), None, None]),
            ) as save,
        ):
            clock.now.return_value = ended
            if event == "leave":
                await tracker.on_member_remove(before)
            else:
                await tracker.on_presence_update(before, after)

            assert tracker._pending_activity == {(123, "Dota 2", start.date()): 300}
            if event == "switch":
                assert tracker.current_activities[123] == ("Counter-Strike 2", ended)
            else:
                assert 123 not in tracker.current_activities

            clock.now.return_value = retried
            await tracker.update_current_activities()

        dota_writes = [call.args[2] for call in save.await_args_list if call.args[1] == "Dota 2"]
        assert dota_writes == [300, 300]
        assert tracker._pending_activity == {}
        if event == "switch":
            assert save.await_args.args == (123, "Counter-Strike 2", 600)

    async def test_midnight_retry_does_not_repeat_already_saved_date(self):
        tracker = ActivityTracker.__new__(ActivityTracker)
        tracker._pending_activity = {}
        tracker.data_manager = MagicMock()
        tracker.data_manager.update_activity = AsyncMock(
            side_effect=[None, RuntimeError("Database unavailable"), None]
        )
        tracker._queue_activity_interval(
            123,
            "Dota 2",
            datetime(2026, 9, 5, 20, 59, tzinfo=UTC),
            datetime(2026, 9, 5, 21, 1, tzinfo=UTC),
        )

        await tracker._flush_pending_activity()
        assert tracker._pending_activity == {(123, "Dota 2", date(2026, 9, 6)): 60}
        await tracker._flush_pending_activity()

        assert tracker.data_manager.update_activity.await_args_list == [
            ((123, "Dota 2", 60), {"target_date": date(2026, 9, 5)}),
            ((123, "Dota 2", 60), {"target_date": date(2026, 9, 6)}),
            ((123, "Dota 2", 60), {"target_date": date(2026, 9, 6)}),
        ]
        assert tracker._pending_activity == {}


class TestActivityTracking:
    """Тесты для отслеживания активности."""

    @pytest.mark.asyncio
    async def test_queue_activity_interval_splits_moscow_midnight(self):
        """Игровой интервал по обе стороны полуночи получает две даты."""
        tracker = ActivityTracker.__new__(ActivityTracker)
        tracker._pending_activity = {}
        tracker.data_manager = MagicMock()
        tracker.data_manager.update_activity = AsyncMock()

        tracker._queue_activity_interval(
            123,
            "Dota 2",
            datetime(2026, 7, 23, 20, 59, 58, tzinfo=UTC),
            datetime(2026, 7, 23, 21, 0, 3, tzinfo=UTC),
        )
        await tracker._flush_pending_activity()

        assert tracker.data_manager.update_activity.await_args_list == [
            ((123, "Dota 2", 2), {"target_date": date(2026, 7, 23)}),
            ((123, "Dota 2", 3), {"target_date": date(2026, 7, 24)}),
        ]

    async def test_scan_all_users_activity(self, mock_bot, mock_guild, mock_member):
        """При запуске выбирается игра, даже если первой указана другая активность."""
        tracker = ActivityTracker(mock_bot)
        mock_bot.guilds = [mock_guild]
        mock_bot.wait_until_ready = AsyncMock()
        mock_guild.members = [mock_member]
        mock_member.bot = False
        mock_member.activities = [
            discord.Activity(type=discord.ActivityType.listening, name="Music"),
            discord.Game("Test Game"),
        ]
        now = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with (
            patch("cogs.activity.is_application", return_value=False),
            patch("cogs.activity.datetime") as clock,
        ):
            clock.now.return_value = now
            await tracker.scan_all_users_activity()

        mock_bot.wait_until_ready.assert_awaited_once()
        assert tracker.current_activities == {mock_member.id: ("Test Game", now)}

    async def test_update_current_activities(self, mock_bot):
        """Повторное сохранение в тот же момент не начисляет уже записанное время."""
        tracker = ActivityTracker(mock_bot)
        now = datetime(2026, 9, 10, 12, tzinfo=UTC)
        tracker.current_activities[123] = ("Test Game", now - timedelta(minutes=30))
        with (
            patch("cogs.activity.datetime") as clock,
            patch.object(tracker.data_manager, "update_activity", new_callable=AsyncMock) as save,
        ):
            clock.now.return_value = now
            await tracker.update_current_activities()
            await tracker.update_current_activities()

        save.assert_awaited_once_with(123, "Test Game", 1800, target_date=date(2026, 9, 10))
        assert tracker.current_activities == {123: ("Test Game", now)}

    @pytest.mark.asyncio
    async def test_on_presence_update_start_game(self, mock_bot):
        """Тест метода on_presence_update (начало новой игры)."""
        activity_tracker = ActivityTracker(mock_bot)

        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = 123456789
        before.name = "Test User"
        before.activities = []

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = 123456789
        after.name = "Test User"

        mock_activity = MagicMock(spec=discord.Activity)
        mock_activity.type = discord.ActivityType.playing
        mock_activity.name = "Test Game"
        after.activities = [mock_activity]

        # Патчим is_application, чтобы он возвращал False
        with patch("cogs.activity.is_application", return_value=False):
            await activity_tracker.on_presence_update(before, after)

            assert after.id in activity_tracker.current_activities
            assert activity_tracker.current_activities[after.id][0] == "Test Game"

    @pytest.mark.asyncio
    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_presence_update_end_game(self, mock_bot):
        """Тест метода on_presence_update (завершение игры)."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 123456789
        game_name = "Test Game"
        start_time = datetime.now(UTC) - timedelta(minutes=30)  # 30 минут назад
        activity_tracker.current_activities[user_id] = (game_name, start_time)

        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = user_id
        before.name = "Test User"

        mock_activity = MagicMock(spec=discord.Activity)
        mock_activity.type = discord.ActivityType.playing
        mock_activity.name = game_name
        before.activities = [mock_activity]

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = user_id
        after.name = "Test User"
        after.activities = []

        # Патчим data_manager.update_activity и is_application
        with (
            patch.object(activity_tracker.data_manager, "update_activity") as mock_update,
            patch("cogs.activity.is_application", return_value=False),
        ):
            await activity_tracker.on_presence_update(before, after)

            # Проверяем, что активность была удалена из current_activities
            assert user_id not in activity_tracker.current_activities

            mock_update.assert_called_once()
            args = mock_update.call_args[0]
            assert args[0] == user_id
            assert args[1] == game_name
            assert 1700 < args[2] < 1900  # Примерно 30 минут в секундах (1800)


class TestBackgroundTasks:
    """Тесты для фоновых задач ActivityTracker."""

    @pytest.mark.asyncio
    async def test_periodic_save(self, mock_bot):
        """Тест задачи periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        with patch.object(activity_tracker, "update_current_activities") as mock_update:
            await activity_tracker.periodic_save()

            mock_update.assert_called_once()

    @pytest.mark.asyncio
    async def test_daily_report(self, mock_bot):
        """Тест задачи daily_report."""
        activity_tracker = ActivityTracker(mock_bot)

        with patch("cogs.activity.run_automatic_daily_report") as mock_run:
            await activity_tracker.daily_report()

            mock_run.assert_called_once_with(activity_tracker)

    @pytest.mark.asyncio
    async def test_monthly_report(self, mock_bot):
        """Тест задачи monthly_report."""
        activity_tracker = ActivityTracker(mock_bot)

        with patch("cogs.activity.run_automatic_monthly_report") as mock_run:
            await activity_tracker.monthly_report()

            mock_run.assert_called_once_with(activity_tracker)


class TestCommands:
    """Тесты для команд ActivityTracker."""

    @pytest.mark.asyncio
    async def test_activity_command(self, mock_bot, mock_context):
        """Тест команды activity_command."""
        expected_date = date(2026, 8, 20)
        activity_tracker = ActivityTracker(mock_bot)

        # Патчим метод activity_command напрямую, а не через __call__
        with (
            patch.object(activity_tracker, "update_current_activities") as mock_update,
            patch.object(activity_tracker.data_manager, "get_daily_stats") as mock_get_stats,
            patch("cogs.activity.ActivityView") as mock_view,
            patch("cogs.activity.moscow_today", return_value=expected_date),
        ):
            # Настраиваем mock_get_stats, чтобы он возвращал тестовые данные
            mock_get_stats.return_value = {123456789: {"Test Game": 3600}}

            mock_view_instance = MagicMock()
            mock_view_instance.get_current_content.return_value = "Test content"
            mock_view.return_value = mock_view_instance

            # Вызываем метод напрямую, а не через команду
            await activity_tracker.activity_command.callback(activity_tracker, mock_context)

            mock_update.assert_called_once()

            mock_get_stats.assert_called_once_with(expected_date)

            mock_view.assert_called_once()
            args = mock_view.call_args[0]
            assert args[0] == mock_bot
            assert args[1] == {123456789: {"Test Game": 3600}}

            mock_context.send.assert_called_once()

            # Проверяем аргументы вызова
            call_args = mock_context.send.call_args

            # Проверяем, что первый аргумент содержит ожидаемый текст
            # или что view был передан как именованный аргумент
            if call_args[0]:  # Если есть позиционные аргументы
                assert "Статистика активности за сегодня" in call_args[0][0]
            else:  # Иначе проверяем именованные аргументы
                assert "view" in call_args[1]
                assert call_args[1]["view"] == mock_view_instance

    @pytest.mark.asyncio
    async def test_report_daily_command(self, mock_bot, mock_context):
        """Тест команды report_daily_command."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_context.channel = MagicMock(spec=discord.TextChannel)

        with patch("cogs.activity.send_daily_report") as mock_send:
            # Настраиваем mock_send, чтобы он возвращал True
            mock_send.return_value = True

            # Вызываем метод напрямую, а не через команду
            await activity_tracker.report_daily_command.callback(
                activity_tracker, mock_context, 2024, 1, 1
            )

            mock_send.assert_called_once()
            args = mock_send.call_args[0]
            assert args[0] == date(2024, 1, 1)
            assert args[1] == mock_bot
            assert args[2] == activity_tracker.data_manager

            # Статус уходит через safe_send → ctx.send(content=..., ephemeral=True)
            mock_context.send.assert_called_once()
            assert "успешно отправлен" in mock_context.send.call_args.kwargs["content"]

    @pytest.mark.asyncio
    async def test_report_monthly_command(self, mock_bot, mock_context):
        """Тест команды report_monthly_command."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_context.channel = MagicMock(spec=discord.TextChannel)

        with patch("cogs.activity.send_monthly_report") as mock_send:
            # Настраиваем mock_send, чтобы он возвращал True
            mock_send.return_value = True

            # Вызываем метод напрямую, а не через команду
            await activity_tracker.report_monthly_command.callback(
                activity_tracker, mock_context, 2024, 1
            )

            mock_send.assert_called_once()
            args = mock_send.call_args[0]
            assert args[0] == 2024
            assert args[1] == 1
            assert args[2] == mock_bot
            assert args[3] == activity_tracker.data_manager

            # Статус уходит через safe_send → ctx.send(content=..., ephemeral=True)
            mock_context.send.assert_called_once()
            assert "успешно отправлен" in mock_context.send.call_args.kwargs["content"]


class TestEventHandlers:
    """Тесты для обработчиков событий ActivityTracker."""

    async def test_on_ready_schedules_one_initial_scan(self, mock_bot):
        tracker = ActivityTracker(mock_bot)
        assert tracker.scan_scheduled is False
        with patch.object(tracker, "scan_all_users_activity") as scan:
            await tracker.on_ready()
            assert tracker.scan_scheduled is True
            scan.assert_awaited_once()
            await tracker.on_ready()
            assert tracker.scan_scheduled is True
            scan.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_presence_update_bot_user(self, mock_bot):
        """Тест метода on_presence_update для бота."""
        activity_tracker = ActivityTracker(mock_bot)

        # Создаем моки для before и after (бот)
        before = MagicMock(spec=discord.Member)
        before.bot = True
        before.id = 123456789

        after = MagicMock(spec=discord.Member)
        after.bot = True
        after.id = 123456789

        await activity_tracker.on_presence_update(before, after)

        assert len(activity_tracker.current_activities) == 0

    @pytest.mark.asyncio
    async def test_on_presence_update_application(self, mock_bot):
        """Тест метода on_presence_update для приложения."""
        activity_tracker = ActivityTracker(mock_bot)

        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = 123456789

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = 123456789

        # Патчим is_application, чтобы он возвращал True
        with patch("cogs.activity.is_application", return_value=True):
            await activity_tracker.on_presence_update(before, after)

            assert len(activity_tracker.current_activities) == 0

    @pytest.mark.asyncio
    async def test_on_presence_update_no_change(self, mock_bot):
        """Тест метода on_presence_update без изменения активности."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_activity = MagicMock(spec=discord.Activity)
        mock_activity.type = discord.ActivityType.playing
        mock_activity.name = "Test Game"

        # Создаем моки для before и after (одинаковая активность)
        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = 123456789
        before.activities = [mock_activity]

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = 123456789
        after.activities = [mock_activity]

        with patch("cogs.activity.is_application", return_value=False):
            await activity_tracker.on_presence_update(before, after)

            assert len(activity_tracker.current_activities) == 0

    @pytest.mark.asyncio
    async def test_on_presence_update_error_handling(self, mock_bot):
        """Тест обработки ошибок в on_presence_update."""
        activity_tracker = ActivityTracker(mock_bot)

        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = 123456789
        before.name = "Test User"
        before.activities = []

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = 123456789
        after.name = "Test User"
        # Имитируем ошибку при доступе к activities
        after.activities = MagicMock(side_effect=Exception("Test error"))

        with patch("cogs.activity.is_application", return_value=False):
            # Вызываем метод on_presence_update (не должен выбрасывать исключение)
            await activity_tracker.on_presence_update(before, after)

            assert len(activity_tracker.current_activities) == 0


class TestBackgroundTasksBeforeLoop:
    """Тесты для методов before_loop фоновых задач."""

    @pytest.mark.asyncio
    async def test_before_periodic_save_success(self, mock_bot):
        """Тест успешного выполнения before_periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.wait_until_ready = AsyncMock()

        await activity_tracker.before_periodic_save()

        mock_bot.wait_until_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_before_periodic_save_runtime_error(self, mock_bot):
        """Тест обработки RuntimeError в before_periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.wait_until_ready = AsyncMock(
            side_effect=RuntimeError("Client has not been properly initialised")
        )

        # Вызываем метод before_periodic_save (не должен выбрасывать исключение)
        await activity_tracker.before_periodic_save()

        mock_bot.wait_until_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_before_periodic_save_other_runtime_error(self, mock_bot):
        """Тест обработки другой RuntimeError в before_periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.wait_until_ready = AsyncMock(side_effect=RuntimeError("Other error"))

        # Вызываем метод before_periodic_save (не должен выбрасывать исключение)
        await activity_tracker.before_periodic_save()

        mock_bot.wait_until_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_before_periodic_save_general_exception(self, mock_bot):
        """Тест обработки общего исключения в before_periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        # Настраиваем mock_bot.wait_until_ready для выброса общего исключения
        mock_bot.wait_until_ready = AsyncMock(side_effect=Exception("General error"))

        # Вызываем метод before_periodic_save (не должен выбрасывать исключение)
        await activity_tracker.before_periodic_save()

        mock_bot.wait_until_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_before_daily_report_success(self, mock_bot):
        """Тест успешного выполнения before_daily_report."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.wait_until_ready = AsyncMock()

        await activity_tracker.before_daily_report()

        mock_bot.wait_until_ready.assert_called_once()

    @pytest.mark.asyncio
    async def test_before_monthly_report_success(self, mock_bot):
        """Тест успешного выполнения before_monthly_report."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.wait_until_ready = AsyncMock()

        await activity_tracker.before_monthly_report()

        mock_bot.wait_until_ready.assert_called_once()


class TestUpdateCurrentActivitiesEdgeCases:
    """Тесты для граничных случаев update_current_activities."""

    @pytest.mark.asyncio
    async def test_update_current_activities_empty(self, mock_bot):
        """Тест update_current_activities с пустыми current_activities."""
        activity_tracker = ActivityTracker(mock_bot)

        # Убеждаемся, что current_activities пуст
        activity_tracker.current_activities = {}

        await activity_tracker.update_current_activities()

        assert len(activity_tracker.current_activities) == 0

    @pytest.mark.asyncio
    async def test_update_current_activities_negative_time(self, mock_bot):
        """Тест update_current_activities с отрицательным временем."""
        activity_tracker = ActivityTracker(mock_bot)

        # Добавляем тестовые данные с временем в будущем
        user_id = 123456789
        game_name = "Test Game"
        future_time = datetime.now(UTC) + timedelta(minutes=30)  # Время в будущем
        activity_tracker.current_activities[user_id] = (game_name, future_time)

        await activity_tracker.update_current_activities()

        assert user_id in activity_tracker.current_activities
        assert activity_tracker.current_activities[user_id][0] == game_name
        # Время должно быть обновлено на текущее
        assert activity_tracker.current_activities[user_id][1] <= datetime.now(UTC)

    @pytest.mark.asyncio
    async def test_update_current_activities_too_long_session(self, mock_bot):
        """Тест update_current_activities со слишком длинной сессией."""
        activity_tracker = ActivityTracker(mock_bot)

        # Добавляем тестовые данные со слишком старым временем
        user_id = 123456789
        game_name = "Test Game"
        old_time = datetime.now(UTC) - timedelta(days=3)  # 3 дня назад
        activity_tracker.current_activities[user_id] = (game_name, old_time)

        # Настраиваем конфиг бота
        mock_bot.settings.timeouts.activity_max_record = 172800  # 2 дня

        await activity_tracker.update_current_activities()

        # Проверяем, что сессия была удалена
        assert user_id not in activity_tracker.current_activities

    @pytest.mark.asyncio
    async def test_update_current_activities_too_short_session(self, mock_bot):
        """Тест update_current_activities со слишком короткой сессией."""
        activity_tracker = ActivityTracker(mock_bot)

        # Добавляем тестовые данные с очень коротким временем
        user_id = 123456789
        game_name = "Test Game"
        recent_time = datetime.now(UTC) - timedelta(seconds=5)  # 5 секунд назад
        activity_tracker.current_activities[user_id] = (game_name, recent_time)

        # Настраиваем конфиг бота
        mock_bot.settings.timeouts.activity_min_record = 10  # 10 секунд

        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            await activity_tracker.update_current_activities()

            mock_update.assert_not_called()

    @pytest.mark.asyncio
    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_update_current_activities_database_error(self, mock_bot):
        """Тест update_current_activities с ошибкой базы данных."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 123456789
        game_name = "Test Game"
        start_time = datetime.now(UTC) - timedelta(minutes=30)
        activity_tracker.current_activities[user_id] = (game_name, start_time)

        # Патчим data_manager.update_activity для выброса исключения
        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            mock_update.side_effect = Exception("Database error")

            # Вызываем метод update_current_activities (не должен выбрасывать исключение)
            await activity_tracker.update_current_activities()

            mock_update.assert_awaited_once()

            assert activity_tracker.current_activities[user_id][1] > start_time
            assert (
                sum(activity_tracker._pending_activity.values()) == mock_update.await_args.args[2]
            )

    @pytest.mark.asyncio
    async def test_update_current_activities_serializes_concurrent_flushes(self, mock_bot):
        """Одновременные midnight/periodic flush не записывают один интервал дважды."""
        activity_tracker = ActivityTracker(mock_bot)
        activity_tracker.periodic_save.cancel()
        activity_tracker.daily_report.cancel()
        activity_tracker.monthly_report.cancel()
        user_id = 123456789
        first_now = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        second_now = first_now + timedelta(seconds=5)
        activity_tracker.current_activities[user_id] = (
            "Dota 2",
            first_now - timedelta(minutes=1),
        )

        write_started = asyncio.Event()
        allow_write = asyncio.Event()

        async def slow_update(*args, **kwargs) -> None:
            write_started.set()
            await allow_write.wait()

        with (
            patch("cogs.activity.datetime") as mock_datetime,
            patch.object(
                activity_tracker.data_manager,
                "update_activity",
                new=AsyncMock(side_effect=slow_update),
            ) as mock_update,
        ):
            mock_datetime.now.side_effect = [first_now, second_now]
            first_flush = asyncio.create_task(activity_tracker.update_current_activities())
            await write_started.wait()
            second_flush = asyncio.create_task(activity_tracker.update_current_activities())
            await asyncio.sleep(0)
            allow_write.set()
            await asyncio.gather(first_flush, second_flush)

        mock_update.assert_awaited_once()
        assert activity_tracker.current_activities[user_id] == ("Dota 2", first_now)

    @pytest.mark.asyncio
    async def test_update_current_activities_final_save(self, mock_bot):
        """Тест update_current_activities с final_save=True."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 123456789
        game_name = "Test Game"
        start_time = datetime.now(UTC) - timedelta(minutes=30)
        activity_tracker.current_activities[user_id] = (game_name, start_time)

        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            await activity_tracker.update_current_activities(final_save=True)

            # Проверяем, что update_activity был вызван (может быть несколько раз из-за asyncio.gather)
            assert mock_update.call_count >= 1

            # Проверяем, что время в памяти НЕ было обновлено (final_save=True)
            assert activity_tracker.current_activities[user_id][1] == start_time


class TestScanAllUsersActivity:
    """Тесты для метода scan_all_users_activity."""

    @pytest.mark.asyncio
    async def test_scan_all_users_activity_with_bots(self, mock_bot):
        """Тест scan_all_users_activity с ботами в списке пользователей."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_guild = MagicMock(spec=discord.Guild)

        mock_bot_member = MagicMock(spec=discord.Member)
        mock_bot_member.bot = True
        mock_bot_member.id = 111111111

        mock_user = MagicMock(spec=discord.Member)
        mock_user.bot = False
        mock_user.id = 222222222
        mock_user.name = "Test User"
        mock_user.activities = []

        # Настраиваем гильдию
        mock_guild.members = [mock_bot_member, mock_user]
        mock_bot.guilds = [mock_guild]

        # Патчим is_application и wait_until_ready
        with (
            patch("cogs.activity.is_application", return_value=False),
            patch.object(mock_bot, "wait_until_ready", new_callable=AsyncMock),
        ):
            await activity_tracker.scan_all_users_activity()

            assert mock_bot_member.id not in activity_tracker.current_activities
            # Проверяем, что обычный пользователь тоже не был добавлен (нет активности)
            assert mock_user.id not in activity_tracker.current_activities

    @pytest.mark.asyncio
    async def test_scan_all_users_activity_with_applications(self, mock_bot):
        """Тест scan_all_users_activity с приложениями в списке пользователей."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_guild = MagicMock(spec=discord.Guild)

        mock_app = MagicMock(spec=discord.Member)
        mock_app.bot = False
        mock_app.id = 333333333

        # Настраиваем гильдию
        mock_guild.members = [mock_app]
        mock_bot.guilds = [mock_guild]

        # Патчим is_application и wait_until_ready
        with (
            patch("cogs.activity.is_application", return_value=True),
            patch.object(mock_bot, "wait_until_ready", new_callable=AsyncMock),
        ):
            await activity_tracker.scan_all_users_activity()

            assert mock_app.id not in activity_tracker.current_activities

    @pytest.mark.asyncio
    async def test_scan_all_users_activity_with_playing_activity(self, mock_bot):
        """Тест scan_all_users_activity с пользователем, играющим в игру."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_guild = MagicMock(spec=discord.Guild)

        mock_user = MagicMock(spec=discord.Member)
        mock_user.bot = False
        mock_user.id = 444444444
        mock_user.name = "Gaming User"

        mock_activity = MagicMock(spec=discord.Activity)
        mock_activity.type = discord.ActivityType.playing
        mock_activity.name = "Test Game"
        mock_user.activities = [mock_activity]

        # Настраиваем гильдию
        mock_guild.members = [mock_user]
        mock_bot.guilds = [mock_guild]

        # Патчим is_application и wait_until_ready
        with (
            patch("cogs.activity.is_application", return_value=False),
            patch.object(mock_bot, "wait_until_ready", new_callable=AsyncMock),
        ):
            await activity_tracker.scan_all_users_activity()

            assert mock_user.id in activity_tracker.current_activities
            assert activity_tracker.current_activities[mock_user.id][0] == "Test Game"

    @pytest.mark.asyncio
    async def test_scan_all_users_activity_error_handling(self, mock_bot):
        """Тест обработки ошибок в scan_all_users_activity."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_bot.guilds = MagicMock()
        mock_bot.guilds.__bool__.side_effect = Exception("Guild access error")

        with patch.object(mock_bot, "wait_until_ready", new_callable=AsyncMock):
            # Вызываем метод scan_all_users_activity (не должен выбрасывать исключение)
            await activity_tracker.scan_all_users_activity()

            assert len(activity_tracker.current_activities) == 0


class TestPeriodicSaveErrorHandling:
    """Тесты для обработки ошибок в periodic_save."""

    @pytest.mark.asyncio
    async def test_periodic_save_error_handling(self, mock_bot):
        """Тест обработки ошибок в periodic_save."""
        activity_tracker = ActivityTracker(mock_bot)

        # Патчим update_current_activities для выброса исключения
        with patch.object(activity_tracker, "update_current_activities") as mock_update:
            mock_update.side_effect = Exception("Update error")

            # Вызываем метод periodic_save (не должен выбрасывать исключение)
            await activity_tracker.periodic_save()

            mock_update.assert_called_once()


class TestCommandsEdgeCases:
    """Тесты для граничных случаев команд."""

    @pytest.mark.asyncio
    async def test_activity_command_no_data(self, mock_bot, mock_context):
        """Тест команды activity_command без данных."""
        activity_tracker = ActivityTracker(mock_bot)

        with (
            patch.object(activity_tracker, "update_current_activities") as mock_update,
            patch.object(activity_tracker.data_manager, "get_daily_stats") as mock_get_stats,
        ):
            # Настраиваем mock_get_stats, чтобы он возвращал пустые данные
            mock_get_stats.return_value = {}

            # Вызываем метод напрямую
            await activity_tracker.activity_command.callback(activity_tracker, mock_context, False)

            mock_update.assert_awaited_once()
            mock_context.send.assert_called_once()
            assert "никто не играл" in mock_context.send.call_args.kwargs["content"]

    @pytest.mark.asyncio
    async def test_activity_command_test_mode(
        self, mock_bot, mock_context, mock_guild, mock_member
    ):
        """Тест команды activity_command в тестовом режиме."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_context.author.id = 123456789
        mock_context.guild = mock_guild
        mock_guild.members = [mock_member]
        mock_member.bot = False
        mock_member.id = 987654321

        with (
            patch.object(activity_tracker, "update_current_activities") as mock_update,
            patch.object(activity_tracker.data_manager, "get_daily_stats") as mock_get_stats,
            patch("cogs.activity.ActivityView") as mock_view,
        ):
            # Настраиваем mock_get_stats, чтобы он возвращал пустые данные
            mock_get_stats.return_value = {}

            mock_view_instance = MagicMock()
            mock_view_instance.get_current_content.return_value = "Test content"
            mock_view.return_value = mock_view_instance

            await activity_tracker.activity_command.callback(activity_tracker, mock_context, True)

            mock_update.assert_awaited_once()
            mock_view.assert_called_once()
            args = mock_view.call_args[0]
            assert args[1]  # Должны быть тестовые данные

            mock_context.send.assert_called_once()
            call_args = mock_context.send.call_args
            assert "[ТЕСТ]" in call_args[1]["content"]


def test_legacy_profile_aliases_are_not_registered() -> None:
    registered = {command.name for command in ActivityTracker.__cog_commands__}

    assert registered.isdisjoint({"mystats", "mystatsall"})


# Локальный cog_command_error удалён — обработка ошибок централизована
# в handlers/events.py.


class TestReportCommandsEdgeCases:
    """Тесты для граничных случаев команд отчетов."""

    @pytest.mark.asyncio
    async def test_report_daily_command_future_date(self, mock_bot, mock_context):
        """Тест команды report_daily_command с будущей датой."""
        activity_tracker = ActivityTracker(mock_bot)

        # Получаем завтрашнюю дату
        tomorrow = date.today() + timedelta(days=1)

        await activity_tracker.report_daily_command.callback(
            activity_tracker, mock_context, tomorrow.year, tomorrow.month, tomorrow.day
        )

        # Ошибка уходит через safe_send_error → ctx.send(embed=...)
        mock_context.send.assert_called_once()
        assert "будущую дату" in mock_context.send.call_args.kwargs["embed"].description

    @pytest.mark.asyncio
    async def test_report_daily_command_invalid_date(self, mock_bot, mock_context):
        """Тест команды report_daily_command с некорректной датой."""
        activity_tracker = ActivityTracker(mock_bot)

        # Вызываем метод с некорректной датой (32 день)
        await activity_tracker.report_daily_command.callback(
            activity_tracker, mock_context, 2024, 1, 32
        )

        # Ошибка уходит через safe_send_error → ctx.send(embed=...)
        mock_context.send.assert_called_once()
        assert "Некорректная дата" in mock_context.send.call_args.kwargs["embed"].description

    @pytest.mark.asyncio
    async def test_report_daily_command_failed(self, mock_bot, mock_context):
        """Тест команды report_daily_command с неудачной отправкой."""
        activity_tracker = ActivityTracker(mock_bot)

        mock_context.channel = MagicMock(spec=discord.TextChannel)
        mock_context.defer = AsyncMock()

        # Патчим send_daily_report для возврата False
        with patch("cogs.activity.send_daily_report") as mock_send:
            mock_send.return_value = False

            await activity_tracker.report_daily_command.callback(
                activity_tracker, mock_context, 2024, 1, 1
            )

            # Статус неудачи уходит через safe_send → ctx.send(content=...)
            mock_context.send.assert_called_once()
            assert "Не удалось отправить" in mock_context.send.call_args.kwargs["content"]

    @pytest.mark.asyncio
    async def test_report_monthly_command_invalid_month(self, mock_bot, mock_context):
        """Тест команды report_monthly_command с неверным месяцем."""
        activity_tracker = ActivityTracker(mock_bot)

        await activity_tracker.report_monthly_command.callback(
            activity_tracker,
            mock_context,
            2024,
            13,  # Месяц 13 - неверный
        )

        # Ошибка уходит через safe_send_error → ctx.send(embed=...)
        mock_context.send.assert_called_once()
        assert "Неверный номер месяца" in mock_context.send.call_args.kwargs["embed"].description

    @pytest.mark.asyncio
    async def test_report_monthly_command_invalid_year(self, mock_bot, mock_context):
        """Тест команды report_monthly_command с неверным годом."""
        activity_tracker = ActivityTracker(mock_bot)

        await activity_tracker.report_monthly_command.callback(
            activity_tracker,
            mock_context,
            2010,
            1,  # Год 2010 - слишком старый
        )

        # Ошибка уходит через safe_send_error → ctx.send(embed=...)
        mock_context.send.assert_called_once()
        assert "Некорректный год" in mock_context.send.call_args.kwargs["embed"].description

    @pytest.mark.asyncio
    async def test_report_monthly_command_current_month(self, mock_bot, mock_context):
        """Тест команды report_monthly_command для текущего месяца."""
        activity_tracker = ActivityTracker(mock_bot)

        # Получаем текущий месяц и год
        today = date.today()

        await activity_tracker.report_monthly_command.callback(
            activity_tracker, mock_context, today.year, today.month
        )

        # Ошибка уходит через safe_send_error → ctx.send(embed=...)
        mock_context.send.assert_called_once()
        assert (
            "текущий или будущий месяц" in mock_context.send.call_args.kwargs["embed"].description
        )


class TestCogUnloadErrorHandling:
    """Тесты для обработки ошибок при выгрузке кога."""

    @pytest.mark.asyncio
    async def test_cog_unload_runtime_error(self, mock_bot):
        """Тест выгрузки кога с RuntimeError."""
        activity_tracker = ActivityTracker(mock_bot)

        with (
            patch.object(activity_tracker.daily_report, "cancel") as mock_daily_report,
            patch.object(activity_tracker.monthly_report, "cancel") as mock_monthly_report,
            patch.object(activity_tracker.periodic_save, "cancel") as mock_periodic_save,
            patch.object(activity_tracker, "update_current_activities") as mock_update,
        ):
            mock_update.side_effect = RuntimeError("Event loop stopped")

            # Вызываем метод cog_unload (не должен выбрасывать исключение)
            await activity_tracker.cog_unload()

            mock_daily_report.assert_called_once()
            mock_monthly_report.assert_called_once()
            mock_periodic_save.assert_called_once()

            mock_update.assert_called_once_with(final_save=True)

    @pytest.mark.asyncio
    async def test_cog_unload_general_exception(self, mock_bot):
        """Тест выгрузки кога с общим исключением."""
        activity_tracker = ActivityTracker(mock_bot)

        with (
            patch.object(activity_tracker.daily_report, "cancel") as mock_daily_report,
            patch.object(activity_tracker.monthly_report, "cancel") as mock_monthly_report,
            patch.object(activity_tracker.periodic_save, "cancel") as mock_periodic_save,
            patch.object(activity_tracker, "update_current_activities") as mock_update,
        ):
            # Настраиваем mock_update для выброса общего исключения
            mock_update.side_effect = Exception("General error")

            # Вызываем метод cog_unload (не должен выбрасывать исключение)
            await activity_tracker.cog_unload()

            mock_daily_report.assert_called_once()
            mock_monthly_report.assert_called_once()
            mock_periodic_save.assert_called_once()

            mock_update.assert_called_once_with(final_save=True)


class TestSetupFunction:
    """Тесты для функции setup."""

    @pytest.mark.asyncio
    async def test_setup_function(self, mock_bot):
        """Тест функции setup."""
        # Импортируем функцию setup
        from cogs.activity import setup

        mock_bot.add_cog = AsyncMock()

        await setup(mock_bot)

        mock_bot.add_cog.assert_called_once()
        cog_instance = mock_bot.add_cog.call_args[0][0]
        assert isinstance(cog_instance, ActivityTracker)
        assert cog_instance.bot == mock_bot


class TestOnPresenceUpdateComplexScenarios:
    """Тесты для сложных сценариев on_presence_update."""

    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_presence_update_game_switch(self, mock_bot, mock_member):
        """При смене игры предыдущая сессия сохраняется до начала новой."""
        tracker = ActivityTracker(mock_bot)
        now = datetime.now(UTC)
        tracker.current_activities[mock_member.id] = ("Old Game", now - timedelta(minutes=30))
        before = MagicMock(spec=discord.Member, id=mock_member.id, bot=False)
        before.activities = [discord.Game("Old Game")]
        mock_member.bot = False
        mock_member.activities = [discord.Game("New Game")]
        with (
            patch.object(tracker.data_manager, "update_activity", new_callable=AsyncMock) as save,
            patch("cogs.activity.is_application", return_value=False),
        ):
            await tracker.on_presence_update(before, mock_member)

        save.assert_awaited_once_with(
            mock_member.id, "Old Game", 1800, target_date=date(2026, 9, 10)
        )
        assert tracker.current_activities == {mock_member.id: ("New Game", now)}

    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_presence_update_short_session(self, mock_bot, mock_member):
        """Пятисекундная сессия закрывается без записи в базу."""
        tracker = ActivityTracker(mock_bot)
        start = datetime.now(UTC) - timedelta(seconds=5)
        tracker.current_activities[mock_member.id] = ("Short Game", start)
        before = MagicMock(spec=discord.Member, id=mock_member.id, bot=False)
        before.activities = [discord.Game("Short Game")]
        mock_member.bot = False
        mock_member.activities = []
        with (
            patch.object(tracker.data_manager, "update_activity", new_callable=AsyncMock) as save,
            patch("cogs.activity.is_application", return_value=False),
        ):
            await tracker.on_presence_update(before, mock_member)

        save.assert_not_awaited()
        assert mock_member.id not in tracker.current_activities


class TestOnMemberRemove:
    """Тесты для обработчика on_member_remove."""

    @pytest.mark.asyncio
    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_member_remove_cleans_up_session(self, mock_bot):
        """Тест: при выходе участника с активной сессией она сохраняется в БД и удаляется."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 384486431680364545
        game_name = "Clair Obscur: Expedition 33"
        start_time = datetime.now(UTC) - timedelta(minutes=10)
        activity_tracker.current_activities[user_id] = (game_name, start_time)

        # Настраиваем пороги
        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        # Мок участника, покидающего сервер
        member = MagicMock(spec=discord.Member)
        member.bot = False
        member.id = user_id
        member.name = "Ghost User"

        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            await activity_tracker.on_member_remove(member)

            # Сессия удалена из памяти
            assert user_id not in activity_tracker.current_activities

            # update_activity вызван через create_task
            mock_update.assert_called_once()
            args = mock_update.call_args[0]
            assert args[0] == user_id
            assert args[1] == game_name
            assert 590 < args[2] < 610  # ~600 сек (10 мин)

    @pytest.mark.asyncio
    async def test_on_member_remove_no_active_session(self, mock_bot):
        """Тест: если у покинувшего участника нет сессии, ничего не происходит."""
        activity_tracker = ActivityTracker(mock_bot)

        member = MagicMock(spec=discord.Member)
        member.bot = False
        member.id = 999999999
        member.name = "No Session User"

        # Не должно быть ошибок
        await activity_tracker.on_member_remove(member)
        assert 999999999 not in activity_tracker.current_activities

    @pytest.mark.asyncio
    async def test_on_member_remove_bot_ignored(self, mock_bot):
        """Тест: боты игнорируются."""
        activity_tracker = ActivityTracker(mock_bot)

        member = MagicMock(spec=discord.Member)
        member.bot = True
        member.id = 111111111

        # Добавляем фиктивную сессию для бота (не должно быть в реальности)
        activity_tracker.current_activities[111111111] = ("Bot Game", datetime.now(UTC))

        await activity_tracker.on_member_remove(member)

        # Сессия не удалена, т.к. бот игнорируется
        assert 111111111 in activity_tracker.current_activities

    @pytest.mark.asyncio
    async def test_on_member_remove_short_session_not_saved(self, mock_bot):
        """Тест: слишком короткая сессия не записывается в БД."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 123456789
        game_name = "Quick Game"
        start_time = datetime.now(UTC) - timedelta(seconds=3)
        activity_tracker.current_activities[user_id] = (game_name, start_time)

        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        member = MagicMock(spec=discord.Member)
        member.bot = False
        member.id = user_id
        member.name = "Quick User"

        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            await activity_tracker.on_member_remove(member)

            assert user_id not in activity_tracker.current_activities
            mock_update.assert_not_called()


class TestStaleSessionCleanup:
    """Тесты для очистки устаревших сессий в update_current_activities."""

    @pytest.mark.asyncio
    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_stale_session_removed(self, mock_bot):
        """Сессия отсутствующего участника сохраняется перед удалением из памяти."""
        activity_tracker = ActivityTracker(mock_bot)

        stale_user_id = 384486431680364545
        game_name = "Ghost Game"
        start_time = datetime.now(UTC) - timedelta(minutes=10)
        activity_tracker.current_activities[stale_user_id] = (game_name, start_time)

        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        # Бот на одном сервере, но пользователь не найден
        guild = MagicMock(spec=discord.Guild)
        guild.get_member = MagicMock(return_value=None)
        mock_bot.guilds = [guild]

        with patch.object(activity_tracker.data_manager, "update_activity") as mock_update:
            await activity_tracker.update_current_activities()

            assert stale_user_id not in activity_tracker.current_activities
            mock_update.assert_awaited_once()
