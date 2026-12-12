"""Запуск PD Bot и завершение работы Discord, сетевых клиентов и SQLite."""

import asyncio
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import discord
from discord import Intents, app_commands
from discord.ext import commands

from config import BotSettings, get_settings
from utils.database import DB_PATH, close_database, initialize_database
from utils.error_handler import handle_app_command_error
from utils.game_api import prune_expired_cache
from utils.logging_utils import setup_logging

logger: logging.Logger = logging.getLogger("bot.main")

BOT_CLOSE_TIMEOUT_SECONDS = 3.0
RESOURCE_CLOSE_TIMEOUT_SECONDS = 2.0
DATABASE_CLOSE_TIMEOUT_SECONDS = 2.0


def get_runtime_revision() -> str:
    """Возвращает идентификатор сборки для логов и production-диагностики."""
    return os.getenv("BOT_REVISION", "").strip() or "development"


class AppCommandTree(app_commands.CommandTree):
    """Передаёт ошибки slash-команд общему обработчику."""

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        await handle_app_command_error(interaction, error)


class MyBot(commands.Bot):
    """Discord-бот с общими настройками и путём к журналу текущего запуска."""

    def __init__(self, settings: BotSettings, log_path: Path) -> None:
        """Создаёт клиента с настройками и журналом текущего запуска."""
        intents = Intents.default()
        intents.message_content = True
        intents.messages = True
        intents.members = True
        intents.presences = True

        super().__init__(command_prefix=settings.prefix, intents=intents, tree_cls=AppCommandTree)
        self.settings = settings
        self.log_file_path = str(log_path)

    async def setup_hook(self) -> None:
        """После входа загружает расширения и синхронизирует их команды до запуска Gateway."""
        # До login() фоновые задачи когов не могут ждать READY, а у Lavalink нет ID бота.
        await load_cogs(self)
        guild_id = self.settings.guild_id
        logger.info("Синхронизация slash-команд...")
        try:
            if guild_id:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                self.tree.clear_commands(guild=None)
                await self.tree.sync()
                scope = f"в гильдию {guild_id}"
            else:
                synced = await self.tree.sync()
                scope = "глобально (раскатка до часа; задай GUILD_ID для мгновенного синка)"
            logger.info(
                f"Синхронизировано {len(synced)} команд {scope}: "
                f"{', '.join(cmd.name for cmd in synced)}"
            )
        except Exception as e:
            logger.error(f"Не удалось синхронизировать команды: {e}")


async def load_cogs(bot: MyBot) -> None:
    """Загружает коги и обработчики событий.

    Ошибка любого расширения прерывает запуск, чтобы бот не работал с неполным набором команд.
    """
    logger.info("Загрузка когов команд...")
    cogs_dir = Path("./cogs")
    for filepath in sorted(cogs_dir.glob("*.py")):
        if filepath.name == "__init__.py":
            continue
        cog_module = f"cogs.{filepath.stem}"
        try:
            await bot.load_extension(cog_module)
        except Exception:
            logger.exception("Ошибка при загрузке кога %s", filepath.name)
            raise

    logger.info("Загрузка обработчиков событий...")
    try:
        await bot.load_extension("handlers.events")
        logger.info("Загружены обработчики событий")
    except Exception:
        logger.exception("Ошибка при загрузке handlers.events")
        raise

    logger.info("Загрузка обработчика сообщений...")
    try:
        await bot.load_extension("handlers.message_handler")
        logger.info("Загружен обработчик сообщений")
    except Exception:
        logger.exception("Ошибка при загрузке handlers.message_handler")
        raise


async def _run_cleanup_step(
    resource_name: str,
    cleanup: Callable[[], Awaitable[None]],
    timeout_seconds: float,
) -> bool:
    """Закрывает один ресурс за ограниченное время и логирует результат."""
    started_at = asyncio.get_running_loop().time()
    try:
        async with asyncio.timeout(timeout_seconds):
            await cleanup()
    except TimeoutError:
        logger.error(
            "Таймаут %.1f с при закрытии ресурса %s",
            timeout_seconds,
            resource_name,
        )
        return False
    except Exception:
        logger.exception("Ошибка при закрытии ресурса %s", resource_name)
        return False

    elapsed = asyncio.get_running_loop().time() - started_at
    logger.info("Ресурс %s закрыт за %.2f с", resource_name, elapsed)
    return True


async def _shutdown_resources(database_initialized: bool) -> None:
    """Параллельно закрывает сетевые клиенты, затем независимо закрывает БД."""
    from utils.cs_api import close_session as close_cs_session
    from utils.deathbattle_utils import close_session as close_deathbattle_session
    from utils.dota_api import close_session as close_dota_session
    from utils.match_card import close_session as close_match_card_session
    from utils.music import close_nodes

    cleanup_steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
        ("Dota API", close_dota_session),
        ("CS API", close_cs_session),
        ("deathbattle API", close_deathbattle_session),
        ("match-card HTTP", close_match_card_session),
        ("Lavalink", close_nodes),
    )
    await asyncio.gather(
        *(
            _run_cleanup_step(name, cleanup, RESOURCE_CLOSE_TIMEOUT_SECONDS)
            for name, cleanup in cleanup_steps
        )
    )

    if database_initialized:
        await _run_cleanup_step(
            "базы данных",
            close_database,
            DATABASE_CLOSE_TIMEOUT_SECONDS,
        )


def _install_shutdown_handlers(task: asyncio.Task[Any]) -> list[signal.Signals]:
    """Отменяет main-задачу по SIGINT/SIGTERM, чтобы выполнить блок finally."""
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []

    def request_shutdown(received_signal: signal.Signals) -> None:
        if task.done() or task.cancelling():
            return
        logger.info("Получен %s, начинаю корректное завершение", received_signal.name)
        task.cancel()

    for handled_signal in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(
                handled_signal,
                request_shutdown,
                handled_signal,
            )
        except (NotImplementedError, RuntimeError):
            continue
        installed.append(handled_signal)
    return installed


async def main() -> None:
    """Запускает бота и освобождает ресурсы даже при ошибке запуска или отмене задачи."""
    log_path = setup_logging()
    settings = get_settings()
    if not settings.bot_token or settings.bot_token == "test_token_here":
        logger.critical("Токен бота (BOT_TOKEN) не найден в .env! Запуск невозможен.")
        raise SystemExit(1)

    bot = MyBot(settings, log_path)
    database_initialized = False
    current_task = asyncio.current_task()
    installed_signals = _install_shutdown_handlers(current_task) if current_task else []
    try:
        logger.info("Версия сборки: %s", get_runtime_revision())
        logger.info(f"Используется файл базы данных: {DB_PATH}")
        await initialize_database()
        database_initialized = True
        await prune_expired_cache()
        await bot.start(settings.bot_token)
    except asyncio.CancelledError:
        logger.info("Основная задача остановлена по сигналу завершения")
    except Exception:
        logger.exception("Не удалось запустить бота")
        raise
    finally:
        loop = asyncio.get_running_loop()
        shutdown_started_at = loop.time()
        try:
            if not bot.is_closed():
                await _run_cleanup_step(
                    "Discord-клиента",
                    bot.close,
                    BOT_CLOSE_TIMEOUT_SECONDS,
                )
            await _shutdown_resources(database_initialized)
        finally:
            for handled_signal in installed_signals:
                loop.remove_signal_handler(handled_signal)
            logger.info(
                "Корректное завершение заняло %.2f с",
                loop.time() - shutdown_started_at,
            )


if __name__ == "__main__":
    asyncio.run(main())
