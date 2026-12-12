"""Статус бота, выход участников с сервера и ошибки префиксных команд."""

import logging

import discord
from discord.ext import commands

from utils.error_handler import (
    get_error_message,
    get_incident_error_message,
    new_incident_id,
    safe_send_error,
)

logger = logging.getLogger("bot.handlers.events")

# Для ожидаемых ошибок ввода и прав достаточно ответа пользователю.
_KNOWN_PREFIX_ERRORS = (
    commands.MissingRequiredArgument,
    commands.BadArgument,
    commands.MissingPermissions,
    commands.BotMissingPermissions,
    commands.CommandOnCooldown,
    commands.NotOwner,
    commands.MemberNotFound,
    commands.ChannelNotFound,
    commands.RoleNotFound,
)


class Events(commands.Cog):
    """Ког для обработки основных событий Discord.

    Обрабатывает события жизненного цикла бота, такие как готовность к работе,
    присоединение/отключение участников, изменения голосовых состояний и ошибки команд.
    """

    def __init__(self, bot: commands.Bot) -> None:
        """Сохраняет клиент Discord для обработки событий."""
        self.bot: commands.Bot = bot

    async def cog_unload(self) -> None:
        """Отмечает выгрузку обработчика в журнале."""
        logger.info(f"Ког {self.__class__.__name__} выгружается")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Обновляет статус после получения события готовности Discord."""
        logger.info(f"Бот {self.bot.user.name} (ID: {self.bot.user.id}) готов к работе.")
        logger.info(f"Версия discord.py: {discord.__version__}")

        await self.bot.change_presence(activity=discord.Game(name="Делаю милые вещи и пью чай"))
        logger.info("Статус бота установлен.")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Сообщает о выходе участника в #general или в первом доступном канале."""
        try:
            channel = discord.utils.get(member.guild.text_channels, name="general")
            if not channel:
                logger.debug(
                    f"Канал #general не найден на сервере {member.guild.name}, ищем другой канал..."
                )
                channels = [
                    c
                    for c in member.guild.text_channels
                    if c.permissions_for(member.guild.me).send_messages
                ]
                if channels:
                    channel = channels[0]

            if channel:
                await channel.send(f"**{member.name}** ббак")
        except Exception as e:
            logger.error(f"Ошибка в on_member_remove: {e}")

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """Обрабатывает ошибки префиксных команд, возникшие до вызова их обработчиков."""
        if isinstance(error, commands.CommandNotFound):
            return

        incident_id: str | None = None
        if not any(isinstance(error, etype) for etype in _KNOWN_PREFIX_ERRORS):
            incident_id = new_incident_id()
            logger.error(
                f"Необработанная ошибка в префиксной команде '{ctx.command}' "
                f"[{incident_id}]: {error}",
                exc_info=(type(error), error, error.__traceback__),
                extra={
                    "context": {
                        "incident_id": incident_id,
                        "command": str(ctx.command or "unknown"),
                        "user_id": ctx.author.id,
                        "guild_id": ctx.guild.id if ctx.guild else None,
                        "channel_id": ctx.channel.id,
                    }
                },
            )

        message = (
            get_error_message(error)
            if incident_id is None
            else get_incident_error_message(incident_id)
        )
        await safe_send_error(ctx, message)


async def setup(bot: commands.Bot) -> None:
    """Регистрирует общие обработчики событий Discord."""
    await bot.add_cog(Events(bot))
    logger.info("Ког Events добавлен к боту.")
