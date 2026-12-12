"""Учёт сообщений участников и случайные ответы бота."""

import asyncio
import logging
import time

import discord
from discord.ext import commands

from utils.time_utils import MOSCOW_TZ
from utils.user_stats_data_manager import UserStatsDataManager

logger = logging.getLogger("bot.handlers.message_handler")


class MessageHandler(commands.Cog):
    """
    Ког для обработки входящих сообщений пользователей.

    Игнорирует ботов, личные сообщения и команды.
    Применяет кулдаун для предотвращения спама реакциями.
    Вызывает `utils.message_utils.handle_message` для основной логики.
    """

    def __init__(self, bot: commands.Bot) -> None:
        """Подготавливает счётчики сообщений и ограничения частоты ответов."""
        self.bot: commands.Bot = bot
        self.cooldowns: dict[int, float] = {}
        self.stats_manager: UserStatsDataManager = UserStatsDataManager()
        self._stats_tasks: set[asyncio.Task[None]] = set()

    def _on_stats_task_done(self, task: asyncio.Task[None]) -> None:
        """Освобождает ссылку на задачу и сообщает об ошибке фоновой записи."""
        self._stats_tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Ошибка фоновой записи счётчика сообщений")

    async def cog_unload(self) -> None:
        """Дожидается записи счётчиков перед выгрузкой обработчика."""
        if self._stats_tasks:
            await asyncio.gather(*tuple(self._stats_tasks), return_exceptions=True)
        logger.info(f"Ког {self.__class__.__name__} выгружается")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Учитывает обычные сообщения на сервере и ограничивает частоту ответов бота."""
        if message.author.bot or message.guild is None:
            return

        prefixes = await self.bot.get_prefix(message)
        if isinstance(prefixes, str):
            prefixes = [prefixes]

        is_command = False
        if prefixes:
            for p in prefixes:
                if message.content.startswith(p):
                    is_command = True
                    break

        if is_command:
            return

        author_id = message.author.id

        # Ограничение частоты ответов не должно уменьшать число сообщений в Wrapped.
        # После RESUME сообщение может прийти уже в следующие московские сутки.
        posted_on = message.created_at.astimezone(MOSCOW_TZ).date()
        stats_task = asyncio.create_task(
            self.stats_manager.add_message(author_id, target_date=posted_on),
            name=f"message-stats-{author_id}",
        )
        self._stats_tasks.add(stats_task)
        stats_task.add_done_callback(self._on_stats_task_done)

        current_time = time.monotonic()

        if author_id in self.cooldowns and current_time - self.cooldowns[author_id] < 2:
            return

        self.cooldowns[author_id] = current_time

        if len(self.cooldowns) > 200:
            cutoff = current_time - 10
            self.cooldowns = {uid: ts for uid, ts in self.cooldowns.items() if ts > cutoff}

        try:
            from utils.message_utils import handle_message

            await handle_message(message)
        except Exception as e:
            logger.error(f"Ошибка при обработке сообщения: {e}", exc_info=True)


async def setup(bot: commands.Bot) -> None:
    """Регистрирует обработчик сообщений сервера."""
    await bot.add_cog(MessageHandler(bot))
    logger.info("Ког MessageHandler добавлен к боту.")
