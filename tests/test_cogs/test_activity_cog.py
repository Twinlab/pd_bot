"""Тесты для кога ActivityTracker."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import discord
import pytest
from freezegun import freeze_time

from cogs.activity import ActivityTracker, _GameSession
from utils.activity_data_manager import ActivityDataManager
from utils.time_utils import MOSCOW_TZ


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
        assert activity_tracker._disconnected_at is None
        assert activity_tracker._guild_unavailable is False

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
        tracker.current_activities[123] = _GameSession("Dota 2", start)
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
                "add_game_intervals",
                new=AsyncMock(side_effect=[RuntimeError("Database unavailable"), None]),
            ) as save,
        ):
            clock.now.return_value = ended
            if event == "leave":
                await tracker.on_member_remove(before)
            else:
                await tracker.on_presence_update(before, after)

            assert tracker._pending_activity == {(123, "Dota 2", start.date()): 300}
            if event == "switch":
                assert tracker.current_activities[123] == _GameSession("Counter-Strike 2", ended)
            else:
                assert 123 not in tracker.current_activities

            clock.now.return_value = retried
            await tracker.update_current_activities()

        dota = {(123, "Dota 2", start.date()): 300}
        retry = dota.copy()
        if event == "switch":
            retry[(123, "Counter-Strike 2", start.date())] = 600
        assert save.await_args_list == [call(dota), call(retry)]
        assert tracker._pending_activity == {}

    @pytest.mark.parametrize("split_batches", [False, True])
    async def test_midnight_retry_keeps_only_uncommitted_batches(self, mock_bot, split_batches):
        tracker = ActivityTracker(mock_bot)
        save = AsyncMock(
            side_effect=(
                [None, RuntimeError("db"), None] if split_batches else [RuntimeError("db"), None]
            )
        )
        tracker.data_manager.add_game_intervals = save
        tracker._queue_activity_interval(
            123,
            "Dota 2",
            datetime(2026, 9, 5, 20, 59, tzinfo=UTC),
            datetime(2026, 9, 5, 21, 1, tzinfo=UTC),
        )

        first = {(123, "Dota 2", date(2026, 9, 5)): 60}
        second = {(123, "Dota 2", date(2026, 9, 6)): 60}
        batch = first | second
        with patch("utils.activity.pending._BATCH_SIZE", 1 if split_batches else 2):
            await tracker._flush_pending_activity()
            assert tracker._pending_activity == (second if split_batches else batch)
            await tracker._flush_pending_activity()
            await tracker._flush_pending_activity()

        assert save.await_args_list == (
            [call(first), call(second), call(second)]
            if split_batches
            else [call(batch), call(batch)]
        )
        assert tracker._pending_activity == {}


class TestActivityTracking:
    """Тесты для отслеживания активности."""

    @pytest.mark.asyncio
    async def test_queue_activity_interval_splits_moscow_midnight(self):
        """Игровой интервал по обе стороны полуночи получает две даты."""
        tracker = ActivityTracker.__new__(ActivityTracker)
        tracker._pending_activity = {}
        tracker.data_manager = MagicMock()
        tracker.data_manager.add_game_intervals = AsyncMock()

        tracker._queue_activity_interval(
            123,
            "Dota 2",
            datetime(2026, 7, 23, 20, 59, 58, tzinfo=UTC),
            datetime(2026, 7, 23, 21, 0, 3, tzinfo=UTC),
        )
        await tracker._flush_pending_activity()

        tracker.data_manager.add_game_intervals.assert_awaited_once_with(
            {(123, "Dota 2", date(2026, 7, 23)): 2, (123, "Dota 2", date(2026, 7, 24)): 3}
        )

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
        assert tracker.current_activities == {mock_member.id: _GameSession("Test Game", now)}

    async def test_update_current_activities(self, mock_bot):
        """Повторное сохранение в тот же момент не начисляет уже записанное время."""
        tracker = ActivityTracker(mock_bot)
        now = datetime(2026, 9, 10, 12, tzinfo=UTC)
        tracker.current_activities[123] = _GameSession("Test Game", now - timedelta(minutes=30))
        with (
            patch("cogs.activity.datetime") as clock,
            patch.object(
                tracker.data_manager, "add_game_intervals", new_callable=AsyncMock
            ) as save,
        ):
            clock.now.return_value = now
            await tracker.update_current_activities()
            await tracker.update_current_activities()

        save.assert_awaited_once_with({(123, "Test Game", date(2026, 9, 10)): 1800})
        assert tracker.current_activities == {123: _GameSession("Test Game", now, qualified=True)}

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
            assert activity_tracker.current_activities[after.id].game == "Test Game"

    @pytest.mark.asyncio
    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_presence_update_end_game(self, mock_bot):
        """Тест метода on_presence_update (завершение игры)."""
        activity_tracker = ActivityTracker(mock_bot)

        user_id = 123456789
        game_name = "Test Game"
        start_time = datetime.now(UTC) - timedelta(minutes=30)  # 30 минут назад
        activity_tracker.current_activities[user_id] = _GameSession(game_name, start_time)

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

        with (
            patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update,
            patch("cogs.activity.is_application", return_value=False),
        ):
            await activity_tracker.on_presence_update(before, after)

            # Проверяем, что активность была удалена из current_activities
            assert user_id not in activity_tracker.current_activities

            mock_update.assert_awaited_once_with({(user_id, game_name, date(2026, 9, 10)): 1800})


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

    async def test_ready_reconciles_every_snapshot_without_resetting_same_game(
        self, mock_bot, mock_member, mock_guild
    ):
        tracker = ActivityTracker(mock_bot)
        mock_bot.guilds = [mock_guild]
        mock_guild.unavailable = False
        mock_guild.members = [mock_member]
        mock_member.bot = False
        mock_member.roles = []
        mock_member.activities = [discord.Game("Dota 2")]
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime") as clock:
            clock.now.return_value = start
            await tracker.on_guild_available(mock_guild)
            assert not tracker.current_activities
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=50)
            await tracker.on_ready()
            assert tracker.current_activities[mock_member.id] == _GameSession("Dota 2", start)
            mock_member.activities = []
            await tracker.on_ready()
            assert not tracker.current_activities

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

        # Discord может повторно прислать текущую игру при обновлении другого статуса.
        before = MagicMock(spec=discord.Member)
        before.bot = False
        before.id = 123456789
        before.activities = [mock_activity]

        after = MagicMock(spec=discord.Member)
        after.bot = False
        after.id = 123456789
        after.activities = [mock_activity]

        start = datetime.now(UTC) - timedelta(minutes=5)
        session = _GameSession("Test Game", start)
        activity_tracker.current_activities[after.id] = session
        with patch("cogs.activity.is_application", return_value=False):
            await activity_tracker.on_presence_update(before, after)

        assert activity_tracker.current_activities == {after.id: _GameSession("Test Game", start)}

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
    @pytest.mark.parametrize(
        "before", ["before_periodic_save", "before_daily_report", "before_monthly_report"]
    )
    async def test_waits_until_ready(self, mock_bot, before: str):
        tracker = ActivityTracker(mock_bot)
        ready = asyncio.Event()
        mock_bot.wait_until_ready = AsyncMock(side_effect=ready.wait)
        waiting = asyncio.create_task(getattr(tracker, before)())
        await asyncio.sleep(0)
        assert not waiting.done()
        ready.set()
        await waiting
        mock_bot.wait_until_ready.assert_awaited_once()

    @pytest.mark.parametrize(
        "before", ["before_periodic_save", "before_daily_report", "before_monthly_report"]
    )
    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("Client has not been properly initialised"),
            RuntimeError("Another error"),
            ValueError("Invalid state"),
        ],
    )
    async def test_wait_failure_does_not_allow_loop_to_start(self, mock_bot, before, error):
        tracker = ActivityTracker(mock_bot)
        mock_bot.wait_until_ready = AsyncMock(side_effect=error)
        with pytest.raises(type(error), match=str(error)):
            await getattr(tracker, before)()
        mock_bot.wait_until_ready.assert_awaited_once()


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
        activity_tracker.current_activities[user_id] = _GameSession(game_name, future_time)

        await activity_tracker.update_current_activities()

        assert user_id in activity_tracker.current_activities
        assert activity_tracker.current_activities[user_id].game == game_name
        # Время должно быть обновлено на текущее
        assert activity_tracker.current_activities[user_id].cursor <= datetime.now(UTC)

    @pytest.mark.asyncio
    async def test_update_current_activities_too_long_session(self, mock_bot):
        """Тест update_current_activities со слишком длинной сессией."""
        activity_tracker = ActivityTracker(mock_bot)

        # Добавляем тестовые данные со слишком старым временем
        user_id = 123456789
        game_name = "Test Game"
        old_time = datetime.now(UTC) - timedelta(days=3)  # 3 дня назад
        activity_tracker.current_activities[user_id] = _GameSession(game_name, old_time)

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
        activity_tracker.current_activities[user_id] = _GameSession(game_name, recent_time)

        # Настраиваем конфиг бота
        mock_bot.settings.timeouts.activity_min_record = 10  # 10 секунд

        with patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update:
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
        activity_tracker.current_activities[user_id] = _GameSession(game_name, start_time)

        with patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update:
            mock_update.side_effect = Exception("Database error")

            # Вызываем метод update_current_activities (не должен выбрасывать исключение)
            await activity_tracker.update_current_activities()

            expected = {(user_id, game_name, date(2026, 9, 10)): 1800}
            mock_update.assert_awaited_once_with(expected)
            assert activity_tracker.current_activities[user_id].cursor > start_time
            assert activity_tracker._pending_activity == expected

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
        activity_tracker.current_activities[user_id] = _GameSession(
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
                "add_game_intervals",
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

        key = (user_id, "Dota 2", first_now.date())
        assert mock_update.await_args_list == [call({key: 60}), call({key: 5})]
        assert activity_tracker.current_activities[user_id] == _GameSession(
            "Dota 2", second_now, qualified=True
        )

    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_update_current_activities_final_save(self, mock_bot):
        tracker = ActivityTracker(mock_bot)
        tracker.current_activities[123] = _GameSession(
            "Test Game", datetime.now(UTC) - timedelta(minutes=30)
        )
        with patch.object(tracker.data_manager, "add_game_intervals") as save:
            await tracker.update_current_activities(final_save=True)
            await tracker.update_current_activities(final_save=True)

        save.assert_awaited_once_with({(123, "Test Game", date(2026, 9, 10)): 1800})
        assert not tracker.current_activities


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
            assert activity_tracker.current_activities[mock_user.id].game == "Test Game"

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
        tracker.current_activities[mock_member.id] = _GameSession(
            "Old Game", now - timedelta(minutes=30)
        )
        before = MagicMock(spec=discord.Member, id=mock_member.id, bot=False)
        before.activities = [discord.Game("Old Game")]
        mock_member.bot = False
        mock_member.activities = [discord.Game("New Game")]
        with (
            patch.object(
                tracker.data_manager, "add_game_intervals", new_callable=AsyncMock
            ) as save,
            patch("cogs.activity.is_application", return_value=False),
        ):
            await tracker.on_presence_update(before, mock_member)

        save.assert_awaited_once_with({(mock_member.id, "Old Game", date(2026, 9, 10)): 1800})
        assert tracker.current_activities == {mock_member.id: _GameSession("New Game", now)}

    @freeze_time("2026-09-10 12:00:00+00:00", real_asyncio=True)
    async def test_on_presence_update_short_session(self, mock_bot, mock_member):
        """Пятисекундная сессия закрывается без записи в базу."""
        tracker = ActivityTracker(mock_bot)
        start = datetime.now(UTC) - timedelta(seconds=5)
        tracker.current_activities[mock_member.id] = _GameSession("Short Game", start)
        before = MagicMock(spec=discord.Member, id=mock_member.id, bot=False)
        before.activities = [discord.Game("Short Game")]
        mock_member.bot = False
        mock_member.activities = []
        with (
            patch.object(
                tracker.data_manager, "add_game_intervals", new_callable=AsyncMock
            ) as save,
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
        activity_tracker.current_activities[user_id] = _GameSession(game_name, start_time)

        # Настраиваем пороги
        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        # Мок участника, покидающего сервер
        member = MagicMock(spec=discord.Member)
        member.bot = False
        member.id = user_id
        member.name = "Ghost User"

        with patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update:
            await activity_tracker.on_member_remove(member)

            # Сессия удалена из памяти
            assert user_id not in activity_tracker.current_activities

            mock_update.assert_awaited_once_with({(user_id, game_name, date(2026, 9, 10)): 600})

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
        activity_tracker.current_activities[111111111] = _GameSession("Bot Game", datetime.now(UTC))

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
        activity_tracker.current_activities[user_id] = _GameSession(game_name, start_time)

        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        member = MagicMock(spec=discord.Member)
        member.bot = False
        member.id = user_id
        member.name = "Quick User"

        with patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update:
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
        activity_tracker.current_activities[stale_user_id] = _GameSession(game_name, start_time)

        mock_bot.settings.timeouts.activity_min_record = 10
        mock_bot.settings.timeouts.activity_max_record = 43200

        # Бот на одном сервере, но пользователь не найден
        guild = MagicMock(spec=discord.Guild)
        guild.get_member = MagicMock(return_value=None)
        mock_bot.guilds = [guild]

        with patch.object(activity_tracker.data_manager, "add_game_intervals") as mock_update:
            await activity_tracker.update_current_activities()

            assert stale_user_id not in activity_tracker.current_activities
            mock_update.assert_awaited_once()


def _member(game: str | None, uid: int = 1):
    return SimpleNamespace(
        id=uid, name="Test", roles=[], bot=False, activities=[discord.Game(game)] if game else []
    )


@pytest.fixture
def live_tracker(mock_bot, monkeypatch):
    monkeypatch.setattr("cogs.activity.moscow_today", lambda: date(2026, 9, 10))
    guild = mock_bot.guilds[0]
    guild.unavailable = False
    guild.members = [_member("Dota 2")]
    guild.get_member.side_effect = lambda uid: next((m for m in guild.members if m.id == uid), None)
    mock_bot.is_ready.return_value = True
    mock_bot.wait_until_ready = AsyncMock()
    tracker = ActivityTracker(mock_bot)
    tracker.data_manager.add_game_intervals = AsyncMock()
    return tracker, guild, tracker.data_manager.add_game_intervals


class TestReconnect:
    @pytest.mark.parametrize("connected", [True, False])
    async def test_cog_load_scans_only_when_already_connected(self, live_tracker, connected):
        tracker, _, _ = live_tracker
        tracker.bot.is_ready.return_value = connected
        await tracker.cog_load()
        assert bool(tracker.current_activities) is connected
        assert tracker.reports_ready is connected

    async def test_snapshot_is_taken_before_waiting_for_a_previous_write(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            async with tracker._activity_lock:
                clock.now.return_value = start
                scan = asyncio.create_task(tracker.on_ready())
                await asyncio.sleep(0)
                clock.now.return_value += timedelta(seconds=20)
                guild.members = [_member(None)]
                stop = asyncio.create_task(
                    tracker.on_presence_update(_member("Dota 2"), _member(None))
                )
                await asyncio.sleep(0)
            await asyncio.gather(scan, stop)
        save.assert_awaited_once_with({(1, "Dota 2", start.date()): 20})
        assert not tracker.current_activities

    async def test_server_outage_while_waiting_for_a_previous_write(self, live_tracker):
        tracker, guild, save = live_tracker
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 9, 10, 12, tzinfo=UTC)
            await tracker.on_ready()
            async with tracker._activity_lock:
                clock.now.return_value += timedelta(seconds=20)
                lost = asyncio.create_task(tracker.on_guild_unavailable(guild))
                await asyncio.sleep(0)
                clock.now.return_value += timedelta(seconds=90)
                restored = asyncio.create_task(tracker.on_guild_available(guild))
                await asyncio.sleep(0)
            await asyncio.gather(lost, restored)
            assert tracker.current_activities == {1: _GameSession("Dota 2", clock.now.return_value)}
            assert tracker.reports_ready
        save.assert_awaited_once_with({(1, "Dota 2", date(2026, 9, 10)): 20})

    async def test_guild_recovery_cannot_clear_a_later_disconnect(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_guild_unavailable(guild)
            async with tracker._activity_lock:
                restored = asyncio.create_task(tracker.on_guild_available(guild))
                await asyncio.sleep(0)
                clock.now.return_value += timedelta(seconds=15)
                disconnected = asyncio.create_task(tracker.on_disconnect())
                await asyncio.sleep(0)
            await asyncio.gather(restored, disconnected)
            assert tracker._disconnected_at == start + timedelta(seconds=15)
            assert not tracker.reports_ready
            clock.now.return_value += timedelta(minutes=5)
            await tracker.update_current_activities()

        save.assert_awaited_once_with({(1, "Dota 2", start.date()): 15})

    async def test_replayed_rapid_return_with_mutated_member_still_breaks_game(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=20)
            await tracker.on_disconnect()
            clock.now.return_value += timedelta(seconds=75)
            latest = guild.members[0]
            await tracker.on_presence_update(_member("Dota 2"), latest)
            await tracker.on_presence_update(_member(None), latest)
            await tracker.on_resumed()
            assert tracker.current_activities == {1: _GameSession("Dota 2", clock.now.return_value)}
        save.assert_awaited_once_with({(1, "Dota 2", start.date()): 20})

    @pytest.mark.parametrize("game", [None, "Dota 2", "CS2"])
    async def test_full_ready_excludes_unknown_gap_and_stops_stale_game(self, live_tracker, game):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=40)
            await tracker.on_disconnect()
            clock.now.return_value += timedelta(seconds=300)
            await tracker.on_disconnect()
            assert not tracker.reports_ready
            await tracker.update_current_activities()
            clock.now.return_value += timedelta(seconds=300)
            await tracker.update_current_activities()
            save.assert_awaited_once_with({(1, "Dota 2", start.date()): 40})

            guild.members = [_member(game)]
            connected = clock.now.return_value
            await tracker.on_ready()
            assert tracker.reports_ready
            if game:
                assert tracker.current_activities == {1: _GameSession(game, connected)}
            else:
                assert not tracker.current_activities
            for _ in range(3):
                clock.now.return_value += timedelta(seconds=300)
                await tracker.update_current_activities()

        expected = [call({(1, "Dota 2", start.date()): 40})]
        if game:
            expected.extend([call({(1, game, start.date()): 300})] * 3)
        assert save.await_args_list == expected

    @pytest.mark.parametrize("resumed", [False, True])
    async def test_resume_keeps_only_continuous_sessions(self, live_tracker, resumed):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=20)
            await tracker.on_disconnect()
            clock.now.return_value += timedelta(seconds=30)
            if resumed:
                await tracker.on_resumed()
            else:
                await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=15)
            await tracker.on_presence_update(_member("Dota 2"), _member(None))

        seconds = [65] if resumed else [20, 15]
        assert save.await_args_list == [call({(1, "Dota 2", start.date()): t}) for t in seconds]

    @pytest.mark.parametrize("next_game", ["Dota 2", "CS2", None])
    async def test_replayed_exit_cuts_off_old_session(self, live_tracker, next_game):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=20)
            await tracker.on_disconnect()
            clock.now.return_value += timedelta(seconds=90)
            await tracker.on_presence_update(_member("Dota 2"), _member(None))
            await tracker.on_presence_update(_member(None), _member(next_game))
            assert not tracker.current_activities
            guild.members = [_member(next_game)]
            await tracker.on_resumed()
            clock.now.return_value += timedelta(seconds=11)
            await tracker.update_current_activities()

        expected = [call({(1, "Dota 2", start.date()): 20})]
        if next_game:
            expected.append(call({(1, next_game, start.date()): 11}))
        assert save.await_args_list == expected

    async def test_guild_outage_and_disconnect_do_not_restart_early(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=60)
            await tracker.on_disconnect()
            clock.now.return_value += timedelta(seconds=30)
            guild.unavailable = True
            await tracker.on_guild_unavailable(guild)
            assert not tracker.current_activities and not tracker.reports_ready
            clock.now.return_value += timedelta(seconds=120)
            guild.unavailable = False
            await tracker.on_guild_available(guild)
            assert not tracker.current_activities
            clock.now.return_value += timedelta(seconds=20)
            await tracker.on_resumed()
            assert tracker.current_activities == {1: _GameSession("Dota 2", clock.now.return_value)}
            assert tracker.reports_ready
        save.assert_awaited_once_with({(1, "Dota 2", start.date()): 60})

    async def test_server_returns_without_a_new_gateway_session(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=20)
            guild.unavailable = True
            await tracker.on_guild_unavailable(guild)
            assert not tracker.reports_ready
            clock.now.return_value += timedelta(seconds=60)
            guild.unavailable = False
            guild.members = [_member("CS2")]
            await tracker.on_guild_available(guild)
            assert tracker.reports_ready
            assert tracker.current_activities == {1: _GameSession("CS2", clock.now.return_value)}
        save.assert_awaited_once_with({(1, "Dota 2", start.date()): 20})


class TestSessionBoundaries:
    @pytest.mark.parametrize("end_event", ["stop", "leave", "switch", "shutdown"])
    async def test_qualified_tail_counts_once_and_new_session_starts_fresh(
        self, live_tracker, end_event
    ):
        tracker, guild, save = live_tracker
        start = datetime(2026, 9, 10, 12, tzinfo=UTC)
        with patch("cogs.activity.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=6)
            await tracker.update_current_activities()
            save.assert_not_awaited()
            clock.now.return_value += timedelta(seconds=4, milliseconds=800)
            await tracker.update_current_activities()
            assert tracker.current_activities[1].cursor == start + timedelta(seconds=10)
            clock.now.return_value += timedelta(seconds=5, milliseconds=400)
            if end_event == "leave":
                await tracker.on_member_remove(_member("Dota 2"))
            elif end_event == "shutdown":
                await tracker.cog_unload()
            elif end_event == "switch":
                await tracker.on_presence_update(_member("Dota 2"), _member("CS2"))
                await tracker.on_presence_update(_member("Dota 2"), _member("CS2"))
                clock.now.return_value += timedelta(seconds=5)
                await tracker.on_presence_update(_member("CS2"), _member(None))
            else:
                await tracker.on_presence_update(_member("Dota 2"), _member(None))
                await tracker.on_presence_update(_member("Dota 2"), _member(None))
        key = (1, "Dota 2", start.date())
        assert save.await_args_list == [call({key: 10}), call({key: 6})]
        assert not tracker.current_activities

    async def test_midnight_waits_for_threshold_and_failed_write(self, live_tracker):
        tracker, guild, save = live_tracker
        start = datetime(2026, 12, 31, 20, 59, 55, tzinfo=UTC)
        with (
            patch("cogs.activity.datetime", wraps=datetime) as clock,
            patch("cogs.activity.moscow_today", return_value=date(2027, 1, 1)),
        ):
            clock.now.return_value = start
            await tracker.on_ready()
            clock.now.return_value += timedelta(seconds=5)
            await tracker.update_current_activities()
            assert not tracker.reports_ready
            save.assert_not_awaited()
            save.side_effect = [RuntimeError("db"), None]
            clock.now.return_value += timedelta(seconds=5)
            await tracker.update_current_activities()
            assert not tracker.reports_ready
            await tracker.update_current_activities()
            assert tracker.reports_ready
        batch = {(1, "Dota 2", date(2026, 12, 31)): 5, (1, "Dota 2", date(2027, 1, 1)): 5}
        assert save.await_args_list == [call(batch), call(batch)]

    async def test_report_waits_for_midnight_tail_after_slow_periodic_write(self, live_tracker):
        from utils.activity.reports import run_automatic_daily_report

        tracker, _, save = live_tracker
        tracker.report_delivery = None
        tracker.data_manager.get_pending_daily_dates = AsyncMock(return_value=[])
        tracker.data_manager.transfer_daily_to_monthly = AsyncMock(return_value=True)
        midnight = datetime(2026, 12, 31, 21, tzinfo=UTC)
        yesterday = date(2026, 12, 31)
        with (
            patch("cogs.activity.datetime", wraps=datetime) as clock,
            patch("cogs.activity.moscow_today", return_value=date(2027, 1, 1)),
            patch("utils.activity.reports.datetime", wraps=datetime) as reports_clock,
            patch("utils.activity.reports.send_daily_report", return_value=True) as send,
        ):
            clock.now.return_value = midnight - timedelta(seconds=302)
            await tracker.on_ready()
            clock.now.return_value = midnight - timedelta(seconds=2)
            await tracker.update_current_activities()
            clock.now.return_value = midnight + timedelta(seconds=2)
            reports_clock.now.return_value = clock.now.return_value.astimezone(MOSCOW_TZ)

            await run_automatic_daily_report(tracker, flush=False)
            send.assert_not_awaited()
            tracker.data_manager.transfer_daily_to_monthly.assert_not_awaited()

            await run_automatic_daily_report(tracker)
            send.assert_awaited_once()
            assert send.await_args.args[0] == yesterday
            tracker.data_manager.transfer_daily_to_monthly.assert_awaited_once_with(yesterday)
        assert save.await_args_list == [
            call({(1, "Dota 2", yesterday): 300}),
            call({(1, "Dota 2", yesterday): 2, (1, "Dota 2", date(2027, 1, 1)): 2}),
        ]

    @pytest.mark.parametrize(("microseconds", "ready"), [(1_000_000, False), (999_999, True)])
    def test_only_whole_unpaid_seconds_delay_a_qualified_session_report(
        self, live_tracker, microseconds, ready
    ):
        tracker, _, _ = live_tracker
        midnight = datetime(2026, 9, 9, 21, tzinfo=UTC)
        cursor = midnight - timedelta(microseconds=microseconds)
        tracker.current_activities[1] = _GameSession("Dota 2", cursor, qualified=True)
        assert tracker.reports_ready is ready

    @pytest.mark.parametrize("failed", [False, True])
    async def test_cancelled_flush_waits_for_atomic_batch_result(self, live_tracker, failed):
        tracker, guild, save = live_tracker
        started = asyncio.Event()
        release = asyncio.Event()

        async def wait_for_commit(*args, **kwargs):
            started.set()
            await release.wait()
            if failed and save.await_count == 1:
                raise RuntimeError("db")

        save.side_effect = wait_for_commit
        day = date(2026, 12, 31)
        batch = {(1, "A", day): 20, (2, "B", day): 40}
        tracker._pending_activity = batch.copy()
        writing = asyncio.create_task(tracker.update_current_activities())
        await asyncio.wait_for(started.wait(), timeout=1)
        writing.cancel()
        retry = asyncio.create_task(tracker.update_current_activities())
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await writing
        await retry
        assert save.await_args_list == [call(batch)] * (2 if failed else 1)
        assert not tracker._pending_activity
