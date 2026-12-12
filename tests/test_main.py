"""Проверки запуска, синхронизации команд и корректной остановки PD Bot."""

import asyncio
import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import discord
import pytest

import main
from config import BotSettings

LOG_PATH = Path("logs/test.log")


@pytest.fixture
def settings() -> BotSettings:
    return BotSettings(BOT_TOKEN="fake_token", BOT_PREFIX="?", GUILD_ID=None, _env_file=None)


@pytest.fixture
def bot(settings: BotSettings) -> main.MyBot:
    return main.MyBot(settings, LOG_PATH)


def test_import_does_not_start_bot_or_read_configuration() -> None:
    with (
        patch("utils.logging_utils.setup_logging") as logs,
        patch("config.get_settings") as config,
        patch("discord.ext.commands.Bot.__init__", return_value=None) as create_bot,
    ):
        runpy.run_module("main")

    logs.assert_not_called()
    config.assert_not_called()
    create_bot.assert_not_called()


def test_runtime_revision_uses_build_value_or_development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_REVISION", "  abc123  ")
    assert main.get_runtime_revision() == "abc123"
    monkeypatch.setenv("BOT_REVISION", "   ")
    assert main.get_runtime_revision() == "development"


def test_bot_uses_supplied_settings_and_log(bot: main.MyBot, settings: BotSettings) -> None:
    assert bot.settings is settings
    assert bot.command_prefix == "?"
    assert bot.log_file_path == str(LOG_PATH)
    assert isinstance(bot.tree, main.AppCommandTree)
    assert bot.intents == discord.Intents.default() | discord.Intents(
        message_content=True, messages=True, members=True, presences=True
    )


@pytest.mark.parametrize("token", ["", "test_token_here"])
async def test_invalid_token_stops_before_bot_and_database(
    settings: BotSettings, token: str, caplog: pytest.LogCaptureFixture
) -> None:
    settings.bot_token = token
    with (
        patch("main.setup_logging", return_value=LOG_PATH),
        patch("main.get_settings", return_value=settings),
        patch("main.MyBot") as create_bot,
        patch("main.initialize_database") as init_db,
        pytest.raises(SystemExit) as exc,
    ):
        await main.main()

    assert exc.value.code == 1
    assert "Токен бота (BOT_TOKEN) не найден в .env! Запуск невозможен." in caplog.messages
    create_bot.assert_not_called()
    init_db.assert_not_awaited()


async def test_load_cogs_in_order(bot: main.MyBot) -> None:
    files = [Path(f"cogs/{name}.py") for name in ("admin", "activity", "__init__")]
    with (
        patch.object(Path, "glob", return_value=files),
        patch.object(bot, "load_extension") as load,
    ):
        await main.load_cogs(bot)

    assert load.await_args_list == [
        call("cogs.activity"),
        call("cogs.admin"),
        call("handlers.events"),
        call("handlers.message_handler"),
    ]


@pytest.mark.parametrize("failed", ["cogs.activity", "handlers.events", "handlers.message_handler"])
async def test_failed_extension_stops_loading(bot: main.MyBot, failed: str) -> None:
    async def load_extension(name: str) -> None:
        if name == failed:
            raise RuntimeError(name)

    with (
        patch.object(Path, "glob", return_value=[Path("cogs/activity.py")]),
        patch.object(bot, "load_extension", side_effect=load_extension) as load,
        pytest.raises(RuntimeError, match=failed),
    ):
        await main.load_cogs(bot)
    assert load.await_args == call(failed)


async def test_login_initializes_client_before_extensions_and_sync(bot: main.MyBot) -> None:
    """Запускает настоящие задачи статистики с имитацией входа и первого READY."""
    from cogs.activity import ActivityTracker
    from cogs.user_stats import UserStatsTracker

    reports_started = asyncio.Event()
    voice_started = asyncio.Event()

    async def load(client: main.MyBot) -> None:
        assert client.user is not None and client.user.id == 42
        await client.add_cog(ActivityTracker(client))
        await client.add_cog(UserStatsTracker(client))

    async def sync() -> list:
        assert bot.get_cog("ActivityTracker") is not None
        assert bot.get_cog("UserStatsTracker") is not None
        await asyncio.sleep(0)
        return []

    account = {"id": "42", "username": "PD", "discriminator": "0", "avatar": None, "bot": True}
    app = MagicMock(id=42, interactions_endpoint_url=None)
    with (
        patch.object(bot.http, "static_login", return_value=account),
        patch.object(bot, "application_info", return_value=app),
        patch("main.load_cogs", side_effect=load),
        patch.object(bot.tree, "sync", side_effect=sync) as sync_commands,
        patch("cogs.activity.run_automatic_daily_report") as daily,
        patch(
            "cogs.activity.run_automatic_monthly_report",
            side_effect=lambda *args: reports_started.set(),
        ) as monthly,
        patch.object(
            UserStatsTracker, "_flush_active", side_effect=lambda **kwargs: voice_started.set()
        ) as voice,
    ):
        try:
            async with asyncio.timeout(3):
                await bot.login("fake_token")
                sync_commands.assert_awaited_once()
                daily.assert_not_awaited()
                monthly.assert_not_awaited()
                voice.assert_not_awaited()
                bot._handle_ready()
                await asyncio.gather(reports_started.wait(), voice_started.wait())
            daily.assert_awaited_once()
            monthly.assert_awaited_once()
            voice.assert_awaited_once_with(restart=True)
        finally:
            await bot.close()


async def test_failed_load_does_not_publish_partial_command_tree(bot: main.MyBot) -> None:
    with (
        patch("main.load_cogs", side_effect=RuntimeError("broken extension")),
        patch.object(bot.tree, "sync") as sync,
        pytest.raises(RuntimeError, match="broken extension"),
    ):
        await bot.setup_hook()
    sync.assert_not_awaited()


async def test_global_sync_when_no_guild_id(bot: main.MyBot) -> None:
    with (
        patch("main.load_cogs") as load,
        patch.object(bot.tree, "sync", return_value=[]) as sync,
        patch.object(bot.tree, "copy_global_to") as copy,
        patch.object(bot.tree, "clear_commands") as clear,
    ):
        await bot.setup_hook()
    load.assert_awaited_once_with(bot)
    sync.assert_awaited_once_with()
    copy.assert_not_called()
    clear.assert_not_called()


async def test_guild_scoped_sync_when_guild_id_set(bot: main.MyBot) -> None:
    bot.settings.guild_id = 123456789
    guild = discord.Object(id=bot.settings.guild_id)
    with (
        patch("main.load_cogs"),
        patch.object(bot.tree, "sync", return_value=[]) as sync,
        patch.object(bot.tree, "copy_global_to") as copy,
        patch.object(bot.tree, "clear_commands") as clear,
    ):
        await bot.setup_hook()
    copy.assert_called_once_with(guild=guild)
    clear.assert_called_once_with(guild=None)
    assert sync.await_args_list == [call(guild=guild), call()]


async def test_sync_handles_error(bot: main.MyBot, caplog: pytest.LogCaptureFixture) -> None:
    with patch("main.load_cogs"), patch.object(bot.tree, "sync", side_effect=RuntimeError("boom")):
        await bot.setup_hook()
    assert "Не удалось синхронизировать команды: boom" in caplog.messages


@pytest.mark.parametrize("fail_at", [None, "database", "start"])
async def test_startup_and_shutdown_order(
    settings: BotSettings, fail_at: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("main.setup_logging", return_value=LOG_PATH) as logs,
        patch("main.get_settings", return_value=settings) as config,
        patch("main.MyBot", autospec=True) as create_bot,
        patch("main._install_shutdown_handlers", return_value=[]),
        patch("main.initialize_database") as database,
        patch("main.prune_expired_cache") as prune,
        patch("main._shutdown_resources") as shutdown,
    ):
        client = create_bot.return_value
        client.is_closed.return_value = False
        events = MagicMock()
        events.attach_mock(database, "database")
        events.attach_mock(prune, "prune")
        events.attach_mock(client.start, "start")
        events.attach_mock(client.close, "close")
        events.attach_mock(shutdown, "shutdown")

        if fail_at:
            getattr(events, fail_at).side_effect = RuntimeError("Test error")
            with pytest.raises(RuntimeError, match="Test error"):
                await main.main()
            assert "Не удалось запустить бота" in caplog.messages
        else:
            await main.main()

    logs.assert_called_once()
    config.assert_called_once()
    create_bot.assert_called_once_with(settings, LOG_PATH)
    opened = fail_at != "database"
    expected = [call.database()]
    if opened:
        expected.extend([call.prune(), call.start(settings.bot_token)])
    expected.extend([call.close(), call.shutdown(opened)])
    assert events.mock_calls == expected


class TestGracefulShutdown:
    """Ограниченное по времени завершение процесса и ресурсов."""

    async def test_cleanup_step_times_out_without_raising(self) -> None:
        blocker = asyncio.Event()

        async def never_finishes() -> None:
            await blocker.wait()

        with patch("main.logger") as mock_logger:
            result = await main._run_cleanup_step("test", never_finishes, 0.01)

        assert result is False
        mock_logger.error.assert_called_once_with(
            "Таймаут %.1f с при закрытии ресурса %s",
            0.01,
            "test",
        )

    async def test_cleanup_step_logs_exception_and_continues(self) -> None:
        async def fails() -> None:
            raise RuntimeError("boom")

        with patch("main.logger") as mock_logger:
            result = await main._run_cleanup_step("test", fails, 1.0)

        assert result is False
        mock_logger.exception.assert_called_once_with(
            "Ошибка при закрытии ресурса %s",
            "test",
        )

    async def test_database_closes_even_when_network_cleanup_times_out(self) -> None:
        blocker = asyncio.Event()

        async def never_finishes() -> None:
            await blocker.wait()

        close_dota = AsyncMock(side_effect=never_finishes)
        close_cs = AsyncMock()
        close_deathbattle = AsyncMock()
        close_match_card = AsyncMock()
        close_nodes = AsyncMock()
        close_database = AsyncMock()

        with (
            patch("utils.dota_api.close_session", close_dota),
            patch("utils.cs_api.close_session", close_cs),
            patch("utils.deathbattle_utils.close_session", close_deathbattle),
            patch("utils.match_card.close_session", close_match_card),
            patch("utils.music.close_nodes", close_nodes),
            patch("main.close_database", close_database),
            patch("main.RESOURCE_CLOSE_TIMEOUT_SECONDS", 0.01),
        ):
            await main._shutdown_resources(database_initialized=True)

        close_dota.assert_awaited_once()
        close_cs.assert_awaited_once()
        close_deathbattle.assert_awaited_once()
        close_match_card.assert_awaited_once()
        close_nodes.assert_awaited_once()
        close_database.assert_awaited_once()

    def test_signal_handler_requests_task_cancellation(self) -> None:
        task = MagicMock(spec=asyncio.Task)
        task.done.return_value = False
        task.cancelling.return_value = 0
        loop = MagicMock()

        with patch("main.asyncio.get_running_loop", return_value=loop):
            installed = main._install_shutdown_handlers(task)

        assert installed == [main.signal.SIGINT, main.signal.SIGTERM]
        first_call = loop.add_signal_handler.call_args_list[0]
        callback = first_call.args[1]
        callback(*first_call.args[2:])
        task.cancel.assert_called_once_with()
